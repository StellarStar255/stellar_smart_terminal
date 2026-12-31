"""Validate the entire exit plan before arming an installer or ending tasks."""
import os
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

from PyQt6.QtWidgets import QApplication, QMessageBox

import session_host as host
from session_ui import confirm, deadline, duration, label, managed_backend, session_name, state, tr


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
    return tasks, list(host.sessions('metrics'))


def signature(plan):
    tasks, sessions = plan
    return (set((id(t), id(b), bool(managed_backend(t))) for t, b, _ in tasks),
            {s['id']: (s.get('attached'), s.get('deadline'), s.get('ttl'), s.get('ending'),
                       s.get('error'), s.get('revision'), s.get('protocol'), s.get('pid'), s.get('host'), s.get('lease'),
                       s.get('jobs') if not s.get('attached') else None) for s in sessions})


class PlanItem(NamedTuple):
    action: str
    title: str
    detail: str = ''


def _kept_item(info, reconnect, timing=''):
    detail = '#' + info['id'][:6]
    if timing:
        detail += ' · ' + timing
    return PlanItem('reconnect' if reconnect else 'background', session_name(info), detail)


def describe(plan, compatible, reopen, *, quit_all=False):
    tasks, sessions = plan
    unknown = tr('无法确认后台终端兼容性，请稍后更新。', 'Cannot verify session compatibility. Update later.',
                 'Compatibilité inconnue. Réessayez plus tard.')
    live = {i['id']: i for i in sessions}
    for row in sessions:
        prefix = '#' + row['id'][:6] + ' · '
        if row.get('error'):
            raise ValueError(prefix + tr('无法连接宿主，请检查后台终端。', 'Host unreachable. Check background terminals.',
                                         'Hôte inaccessible. Vérifiez les terminaux.'))
        if row.get('ending'):
            raise ValueError(prefix + tr('正在结束，请稍后重试。', 'Stopping. Try again shortly.', 'Arrêt en cours. Réessayez.'))
        if row.get('protocol') != host.PROTOCOL:
            raise ValueError(prefix + tr('保活协议不兼容，请先保存工作。', 'Incompatible session protocol. Save your work first.',
                                         'Protocole incompatible. Enregistrez votre travail.'))
    if sessions and not compatible and not quit_all:
        raise ValueError(unknown)
    lines = []
    seen = set()
    for term, backend, title in tasks:
        if isinstance(backend, host.ManagedBackend) and not backend.ordinary:
            info = live.get(backend.sid, {})
            if not info.get('attached') or info.get('pid') != backend._child_pid:
                raise ValueError(unknown)
            seen.add(backend.sid)
            if not quit_all and backend.keep:
                lines.append(_kept_item(info, reopen, '' if reopen else duration(info['ttl'])))
                continue
        lines.append(PlanItem('stop', title))
    for i in sessions:
        if i['attached'] and i['id'] not in seen:
            raise ValueError(unknown)
        if not i['attached']:
            lines.append(PlanItem('stop', label(i)) if quit_all else _kept_item(i, False, deadline(i)))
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


def confirm_update(parent, items, compatible_sessions):
    from update_dialog import UpdatePlanDialog
    dialog = UpdatePlanDialog(parent, items, compatible_sessions)
    try:
        return bool(dialog.exec())
    finally:
        dialog.deleteLater()


def preflight(parent, compatible, reopen, *, quit_all=False, app_path=None):
    try:
        plan = inventory(parent)
        lines = describe(plan, compatible, reopen, quit_all=quit_all)
        verify_decoder(plan, app_path)
        before = signature(plan)
        if lines and quit_all:
            action = tr('结束所有终端并退出？', 'End all terminals and quit?', 'Tout arrêter et quitter ?')
            stops = tr('将结束', 'Will stop', 'Arrêt')
            if not confirm(parent, action + '\n\n' + '\n'.join(stops + '   ' + item.title for item in lines)):
                return False
        elif lines and not confirm_update(parent, lines, bool(plan[1])):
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
    ids.update(getattr(b, "host_pid", None) for _, b, _ in tasks)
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
                host.request(info['id'], 'end', **host.end_args(info))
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


def arm_recovery(plan, reopen, target_version=''):
    import app_config
    tasks, sessions = plan
    keep = {b.sid for _, b, _ in tasks if isinstance(b, host.ManagedBackend) and b.keep}
    expected = {s['id']: bool(reopen and s['attached']) for s in sessions
                if not s['attached'] or s['id'] in keep}

    def store(cfg):
        cfg['update_restore_windows']['recovery'] = expected
        cfg['update_restore_windows']['target_version'] = target_version
    return app_config.update_config_with(store, description='save recovery targets')


def recovery_issues(expected, rows, attached):
    live = {s['id']: s for s in rows}
    issues = []
    for sid, reconnect in expected.items():
        row = live.get(sid)
        if row and (row.get('outcome') or row.get('ending')):
            reason = state(row)
            if row.get('outcome') in ('failed', 'expired', 'lost'):
                from session_ui import session_detail
                reason += ' · ' + session_detail(row)
        elif not row:
            reason = tr('找不到宿主', 'Host missing', 'Hôte absent')
        elif row.get('error'):
            reason = tr('无法连接宿主', 'Host unreachable', 'Hôte inaccessible')
        elif reconnect and (not row.get('attached') or sid not in attached):
            reason = tr('未重新接管', 'Not reattached', 'Non repris')
        else:
            continue
        issues.append(f'#{sid[:6]} {reason}')
    return issues


def save_report(text):
    import app_config
    import time
    return app_config.update_config({'last_update_report': time.strftime('%Y-%m-%d %H:%M') + '\n' + text})


def last_report(parent):
    import app_config
    from PyQt6.QtCore import Qt
    box = QMessageBox(parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setWindowTitle(tr('升级恢复报告', 'Update recovery report', 'Rapport de reprise'))
    box.setText(app_config.read_config().get('last_update_report') or
                tr('暂无报告', 'No report yet', 'Aucun rapport'))
    box.exec()


def installation_issue(pending):
    from app_updater import get_current_version, parse_version
    from utils import get_data_dir
    path = get_data_dir() / 'installer-result.txt'
    try:
        if path.stat().st_mtime >= float(pending.get('ts', 0)) and path.stat().st_size < 64:
            code = path.read_text('ascii').strip()
            path.unlink()
            return tr('安装或重新启动失败', 'Install or relaunch failed', 'Installation ou relance impossible') + ' · ' + code
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    target = pending.get('target_version')
    if isinstance(target, str) and parse_version(target) and parse_version(target) != parse_version(get_current_version()):
        return tr('未启动目标版本', 'Target version not running', 'Version cible non démarrée') + ' · ' + target
    return ''


def check_recovery(window, check_dir, rollback):
    import threading
    import time
    import app_config
    from PyQt6 import sip
    from PyQt6.QtCore import QTimer
    pending = getattr(window, '_update_recovery', {})
    expected = {sid: reconnect for sid, reconnect in pending.get('recovery', {}).items()
                if isinstance(sid, str) and isinstance(reconnect, bool)}
    until = time.monotonic() + 20
    results = []

    def consume(cfg):
        if pending and cfg.get('update_restore_windows') == pending:
            del cfg['update_restore_windows']

    def collect():
        rows = list(host.sessions()) if expected else []
        missing = expected.keys() - {row['id'] for row in rows}
        if missing:
            rows.extend(row for row in host.recent_exits() if row['id'] in missing)
        results.append(rows)

    def verify():
        if sip.isdeleted(window):
            return
        if not results:
            QTimer.singleShot(100, verify)
            return
        attached = {b.sid for w in windows(window) for group in w.tab_terminals.values()
                    for term in group if term.is_running() and (b := managed_backend(term))}
        rows = results.pop()
        issues = recovery_issues(expected, rows, attached)
        recovered = len(expected) - len(issues)
        if not pending:
            issues.append(tr('缺少恢复记录', 'Recovery plan missing', 'Plan de reprise manquant'))
        finished = {row['id'] for row in rows if row['id'] in expected and (row.get('outcome') or row.get('ending'))}
        if len(issues) > len(finished) and expected and time.monotonic() < until:
            QTimer.singleShot(1000, sample)
            return
        failure = installation_issue(pending) if not rollback else ''
        if failure:
            issues.append(failure)
        if check_dir:
            path = Path(check_dir)
            try:
                if (path.parent != Path('/tmp') or not path.name.startswith('stellar-health-')
                        or path.is_symlink() or path.stat().st_uid != os.getuid()
                        or path.stat().st_mode & 0o077):
                    raise OSError()
                (path / ('incomplete' if issues else 'ready')).touch(exist_ok=False)
            except OSError:
                issues.append(tr('启动验证超时', 'Startup check timed out', 'Délai de vérification dépassé'))
            QTimer.singleShot(1800, lambda: app_config.update_config_with(consume))
        title = tr('升级后终端检查', 'Post-update terminals', 'Terminaux après mise à jour')
        if rollback:
            title = tr('新版启动失败，已恢复旧版', 'Startup failed. Previous version restored',
                       'Échec du démarrage. Version précédente restaurée')
        summary = f'{title} · {recovered}/{len(expected)}' if expected else title
        names = {row['id']: label(row) for row in rows if row['id'] in expected
                 and not row.get('error') and not row.get('ending')}
        active = [names[s] for s in names if s in attached]
        detached = [names[r['id']] for r in rows if r['id'] in names and not r.get('attached')]
        # Persist short IDs only. Titles and working directories stay in memory.
        report = [summary]
        for sid in names:
            status = tr('已接管', 'Attached', 'Repris') if sid in attached else tr('仍在后台', 'Detached', 'En arrière-plan')
            report.append('#' + sid[:6] + ' · ' + status)
        if not save_report('\n'.join(report + issues)):
            issues.append(tr('报告保存失败', 'Report not saved', 'Rapport non enregistré'))
        if active:
            summary += ' · ' + tr('已接管', 'Attached', 'Repris') + ' ' + ', '.join(active)
        if detached:
            summary += ' · ' + tr('仍在后台', 'Detached', 'En arrière-plan') + ' ' + ', '.join(detached)
        if issues or rollback:
            if issues and check_dir:
                issues.append(tr('已保留旧版副本，请检查后台终端。', 'Previous copy retained. Check Background Terminals.',
                                 'Ancienne copie conservée. Vérifiez les terminaux.'))
            retry = {names.get(sid, '#' + sid[:6]): sid for sid, reconnect in expected.items()
                     if reconnect and sid not in attached and sid not in finished}
            show_recovery(window, title, '\n'.join([summary, *issues]), retry)
        else:
            window.statusbar.showMessage(summary, 15000)

    def sample():
        threading.Thread(target=collect, daemon=True).start()
        QTimer.singleShot(100, verify)
    QTimer.singleShot(3000, sample)


def show_recovery(window, title, text, retry):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QInputDialog
    from session_ui import retry_attach
    box = QMessageBox(window)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setWindowTitle(title)
    box.setText(text)
    box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Close))
    if retry:
        action = box.addButton(tr('重试接管…', 'Retry attach…', 'Réessayer…'), QMessageBox.ButtonRole.ActionRole)
    box.exec()
    if retry and box.clickedButton() == action:
        key, ok = QInputDialog.getItem(window, title, tr('选择终端', 'Choose terminal', 'Choisir un terminal'),
                                       list(retry), editable=False)
        if ok:
            retry_attach(window, {retry[key]})
    box.deleteLater()


def backup_candidates(bundle):
    import plistlib
    import re
    import psutil
    matches = []
    try:
        identity = plistlib.loads((bundle / 'Contents/Info.plist').read_bytes())['CFBundleIdentifier']
        paths = list(bundle.parent.iterdir())
    except (OSError, ValueError, TypeError, KeyError, plistlib.InvalidFileException):
        return []
    for path in paths:
        match = re.fullmatch(re.escape(bundle.name) + r'\.updating\.(\d{1,10})(?:\.\d+)?', path.name)
        if not match or path.is_symlink() or not path.is_dir():
            continue
        try:
            pid = int(match[1])
            if pid > 2147483647 or psutil.pid_exists(pid):
                continue
            plist = path / 'Contents/Info.plist'
            if plist.is_symlink() or (path / 'Contents').is_symlink():
                continue
            info = plistlib.loads(plist.read_bytes())
            if info['CFBundleIdentifier'] == identity and info['CFBundleExecutable'] == 'StellarSmartTerminal':
                matches.append((path, str(info.get('CFBundleShortVersionString', '?'))))
        except (OSError, KeyError, ValueError, TypeError, plistlib.InvalidFileException):
            continue
    return matches


def manage_backups(parent, bundle):
    import threading
    import psutil
    from PyQt6 import sip
    from PyQt6.QtCore import QFile, QTimer
    from PyQt6.QtWidgets import QInputDialog
    from app_updater import verify_mac_app_signature
    options = {f'{version} · {path.name}': path for path, version in backup_candidates(bundle)}
    title = tr('旧版副本', 'Previous versions', 'Versions précédentes')
    if not options:
        QMessageBox.information(parent, title, tr('没有旧版副本', 'No previous copies', 'Aucune copie'))
        return
    key, ok = QInputDialog.getItem(parent, title, str(bundle.parent), list(options), editable=False)
    if not ok:
        return
    path = options[key]
    if not confirm(parent, tr('将此旧版副本移到废纸篓？', 'Move this previous copy to Trash?', 'Mettre la copie à la corbeille ?')
                   + '\n' + str(path)):
        return
    moved = []

    def work():
        try:
            original = path.stat()
            if (verify_mac_app_signature(str(path)) or path not in dict(backup_candidates(bundle))
                    or any(path in Path(p.info['exe']).parents for p in psutil.process_iter(['exe']) if p.info['exe'])
                    or not os.path.samestat(original, path.lstat())):
                return
            moved.append(QFile.moveToTrash(str(path))[0])
        except (OSError, psutil.Error):
            return

    def finish():
        if sip.isdeleted(parent):
            return
        if worker.is_alive():
            QTimer.singleShot(150, finish)
        elif not any(moved):
            QMessageBox.warning(parent, title, tr('副本正在使用、无法验证或无法移到废纸篓。',
                                                  'Copy in use, unverified or cannot move to Trash.',
                                                  'Copie active, non vérifiée ou impossible à déplacer.'))
        else:
            parent.session_result.setText(tr('已移到废纸篓', 'Moved to Trash', 'Mis à la corbeille'))
    worker = threading.Thread(target=work)
    worker.start()
    QTimer.singleShot(150, finish)
