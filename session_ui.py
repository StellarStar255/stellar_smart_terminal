"""Opt-in session actions. No host, tray, or network service on ordinary startup."""
import os
import threading
import time

from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox,
                             QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from i18n import get_language
import session_host as host


def tr(zh, en, fr):
    lang = get_language()
    return zh if lang.startswith('zh') else fr if lang == 'fr' else en


def heading():
    return tr('后台终端', 'Background terminals', 'Terminaux en arrière-plan')


def create_text():
    return tr('新建保活终端…', 'New persistent terminal…', 'Nouveau terminal persistant…')


def duration(ttl):
    if not ttl:
        return tr('手动结束', 'Until stopped', 'Arrêt manuel')
    if ttl == 1800:
        return '30 min'
    return str(ttl // 3600) + tr(' 小时', ' h', ' h')


def durations():
    combo = QComboBox()
    for ttl in (1800, 7200, host.DEFAULT_TTL, 86400, 0):
        combo.addItem(duration(ttl), ttl)
    combo.setCurrentIndex(2)
    return combo


def warning():
    return tr('退出界面后仍占用资源。到期将结束终端，包括仍在运行的任务。',
              'Uses resources after closing. Expiry ends even running tasks.',
              'Le terminal utilise des ressources et sera arrêté à échéance, même si une tâche est en cours.')


def choose(parent, ttl=host.DEFAULT_TTL):
    dialog = QDialog(parent)
    dialog.setWindowTitle(heading())
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(tr('后台保留时间', 'Keep in background', 'Durée en arrière-plan')))
    combo = durations()
    combo.setCurrentIndex(max(0, combo.findData(ttl)))
    layout.addWidget(combo)
    note = QLabel(warning())
    note.setWordWrap(True)
    layout.addWidget(note)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.resize(390, 160)
    return combo.currentData() if dialog.exec() else None


def managed_backend(term):
    b = getattr(term, '_backend', None)
    return b if isinstance(b, host.ManagedBackend) and b.keep and b.is_running else None


def save_session_ids(tab, page, terms):
    import pane_layout
    if any(managed_backend(t) for t in terms):
        ordered = pane_layout.workspace_panes(page) if len(terms) > 1 else terms
        tab['live_sessions'] = [getattr(managed_backend(t), 'sid', None) for t in ordered]


def restore_tabs(win, tabs, cur):
    import pane_layout
    if not any(isinstance(item, dict) and item.get('live_sessions') for item in tabs):
        return False
    live = {s['id']: s for s in host.sessions() if not s.get('error') and not s['attached']}
    if not live or win.terminal is None or win.terminal.has_started():
        return False
    rows = []
    for i, item in enumerate(tabs):
        if not isinstance(item, dict):
            continue
        ids = item.get('live_sessions')
        ids = ids if isinstance(ids, list) else []
        matches = [live.pop(key, None) if isinstance(key, str) else None for key in ids]
        if any(matches) or i == cur:
            rows.append((i, item, matches))
    if not any(any(row[2]) for row in rows):
        return False
    current = 0
    for n, (i, item, matches) in enumerate(rows):
        idx = win._add_new_tab() if n else 0
        if i == cur:
            current = idx
        win.tab_widget.setCurrentIndex(idx)
        page = win.tab_widget.widget(idx)
        term = win.tab_terminals[idx][0]
        cwd = item.get('cwd')
        if isinstance(cwd, str) and os.path.isdir(cwd):
            win.tab_cwds[idx] = cwd
            term.set_working_dir(cwd)
        pane_layout.restore_preferences(term, item)
        if item.get('name'):
            page._custom_tab_name = item['name']
            win.tab_widget.setTabText(idx, item['name'])
        elif any(matches):
            win.tab_widget.setTabText(idx, next(m['title'] for m in matches if m))
        geometry = item.get('pane_geometry')
        if pane_layout.slots(geometry) > 1:
            pane_layout.apply(win, geometry, restoring=True)
            page = win.tab_widget.widget(idx)
            pane_layout.restore_details(page, item.get('pane_details'))
        for pane, info in zip(pane_layout.workspace_panes(page), matches):
            if info:
                attach(pane, info)
    win.tab_widget.setCurrentIndex(current)
    return True


def attach(term, info):
    term.set_working_dir(info['cwd'])
    # Never replay a preset on reattach, including when the host is gone.
    term.start_process([], cwd=info['cwd'], managed=dict(sid=info['id']))


def start_async(term, backend, request):
    size = term.term_cols, term.term_rows
    thread = threading.Thread(target=backend.start, args=(*request[:2], *size), daemon=True)
    thread.start()

    def ready():
        if sip.isdeleted(term) or term._cleaned_up or term._backend is not backend:
            backend.stop(detach=backend.existing)
            return
        if thread.is_alive() or term._reflow_inflight:
            QTimer.singleShot(25, ready)
            return
        if not backend.is_running:
            term._finish_process_start(request, False)
            term._failed_process_start = None
            return
        from session_screen import restore
        try:
            with term._screen_lock:
                term.screen, term.stream = restore(backend.initial, term.term_cols, term.term_rows)
                backend.initial = None
                term.screen.process_input_writer = term._forward_process_input
                term._mouse_mode = term.screen._mouse_mode
                term._focus_report_mode = term.screen._focus_report
                term._history_count_cached = term._history_count_locked()
            backend.resize(term.term_cols, term.term_rows)
            term._invalidate_render_cache()
            term.update()
        except Exception as exc:
            backend.stop(detach=True)
            term._report_start_failure(request, str(exc))
            term._failed_process_start = None
            return
        backend.listen()
        term._finish_process_start(request, True)
        win = getattr(term, '_owner_window', None)
        if win is not None:
            win._checkpoint_workspace()
            idx = win._find_tab_of_terminal(term)
            if idx is not None:
                win.tab_widget.setTabToolTip(idx, heading() + ' · ' + duration(backend.ttl))
                mark_tab(win, idx)
    QTimer.singleShot(20, ready)


def mark_tab(win, idx):
    from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
    if not any(managed_backend(t) for t in win.tab_terminals.get(idx, [])):
        win.tab_widget.setTabIcon(idx, QIcon())
        win.tab_widget.setTabToolTip(idx, '')
        return
    pix = QPixmap(16, 16)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor('#31c998'))
    painter.drawEllipse(4, 4, 8, 8)
    painter.end()
    win.tab_widget.setTabIcon(idx, QIcon(pix))


def preset_options(preset, cwd):
    ttl = preset.get('background_seconds')
    if type(ttl) is int and ttl in (0, 1800, 7200, 28800, 86400):
        return dict(title=f"{preset.get('name')} · {os.path.basename(cwd)}", ttl=ttl)


def create(win, preset=False, split=None):
    from dialogs import get_terminal_shell
    ttl = choose(win)
    if ttl is None:
        return
    cwd = (win.terminal.get_cwd() if win.terminal else None) or win._window_cwd
    if preset:
        name = win.preset_combo.currentText()
        win._start_session(cwd=cwd, manual=True, managed=dict(title=f'{name} · {os.path.basename(cwd)}', ttl=ttl))
    elif split:
        split(managed=dict(title=f'Shell · {os.path.basename(cwd)}', ttl=ttl))
    else:
        win._add_new_tab(tab_cwd=cwd)
        win.terminal.start_process([get_terminal_shell()], cwd=cwd,
                                   managed=dict(title=f'Shell · {os.path.basename(cwd)}', ttl=ttl))


def context_menu(win, button, preset):
    def show(point):
        menu = QMenu(win)
        populate(menu, win, preset=preset)
        menu.exec(button.mapToGlobal(point))
        menu.deleteLater()
    button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    button.customContextMenuRequested.connect(show)


def resume_codex(win):
    from dialogs import get_terminal_shell
    cwd = (win.terminal.get_cwd() if win.terminal else None) or win._window_cwd
    win._add_new_tab(tab_name='Codex', tab_cwd=cwd)
    win.terminal.start_process([get_terminal_shell()], cwd=cwd, preset_commands=['codex resume'])


def populate(menu, win, *, preset=False, term=None):
    if term is not None:
        b = managed_backend(term)
        if b:
            menu.addAction(tr('下次关闭时结束', 'End when closed', 'Arrêter à la fermeture'),
                           lambda: end_on_close(win, term, b))
            menu.addAction(duration(b.ttl) + '…', lambda: renew(win, b.sid, b.ttl, b))
    menu.addAction(create_text(), lambda: create(win, preset))
    if not preset:
        submenu = menu.addMenu(tr('新建保活分屏', 'Persistent split', 'Volet persistant'))
        submenu.addAction(tr('左右', 'Side by side', 'Côte à côte'),
                          lambda: create(win, split=win._split_current_tab))
        submenu.addAction(tr('上下', 'Stacked', 'Superposés'),
                          lambda: create(win, split=win._split_vertical_current_terminal))
    menu.addAction(heading() + '…', lambda: manager(win))
    if not preset and term is None:
        menu.addAction(tr('选择 Codex 对话继续…', 'Resume a Codex conversation…', 'Reprendre une conversation Codex…'),
                       lambda: resume_codex(win))
    menu.addSeparator()


def end_on_close(win, term, backend):
    if term._backend is backend and backend.transmit(b'C'):
        backend.keep = False
        idx = win._find_tab_of_terminal(term)
        if idx is not None:
            mark_tab(win, idx)
        win._checkpoint_workspace()


def confirm_managed_close(win, panes, window=False):
    from task_guard import task_lines
    active = [b for t in panes if (b := managed_backend(t))]
    ordinary = [t for t in panes if not managed_backend(t)]
    lines = task_lines(ordinary)
    text = [heading()] + [f'{b.title} · {duration(b.ttl)}' for b in active]
    if ordinary:
        text += [tr('普通终端将关闭', 'Ordinary terminals will close', 'Terminaux ordinaires fermés')
                 + f' ({len(ordinary)})']
        text += [' · '.join(filter(None, row[:3])) for row in lines]
    box = QMessageBox(win)
    for b in active:
        b.end_on_cleanup = False
    box.setWindowTitle(heading())
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText('\n'.join(text))
    role = QMessageBox.ButtonRole
    keep = box.addButton(tr('退出并保留', 'Close and keep', 'Fermer et conserver') if window else
                         tr('转入后台', 'Detach', 'Détacher'), role.AcceptRole)
    end = box.addButton(tr('全部结束', 'End listed terminals', 'Tout arrêter'), role.DestructiveRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.exec()
    if [b for t in panes if (b := managed_backend(t))] != active:
        return False
    if box.clickedButton() is end:
        for b in active:
            b.end_on_cleanup = True
        return True
    return box.clickedButton() is keep


def deadline(info):
    ts = info.get('deadline')
    if info.get('ending'):
        return tr('结束中', 'Stopping', 'Arrêt en cours')
    if info.get('attached'):
        return tr('前台', 'Attached', 'Actif')
    return time.strftime('%m-%d %H:%M', time.localtime(ts)) if ts else duration(0)


def renew(parent, sid, ttl, backend=None):
    value = choose(parent, ttl)
    if value is not None:
        try:
            host.request(sid, 'renew', ttl=value)
            if backend:
                backend.ttl = value
        except host.ERRORS as exc:
            QMessageBox.warning(parent, heading(), str(exc))


def notify_background(win):
    if sip.isdeleted(win) or not any(host.directory().glob('*.key')):
        return

    def check():
        pending = [s for s in host.sessions() if detached(s)]
        count.append(len(pending))
    count = []
    def report():
        if sip.isdeleted(win):
            return
        if not count:
            QTimer.singleShot(200, report)
        elif count[0]:
            win.statusbar.showMessage(f'{heading()} ({count[0]})', 10000)
    threading.Thread(target=check, daemon=True).start()
    QTimer.singleShot(300, report)


def end_sessions(parent, items):
    if not items:
        return
    question = tr('确认结束以下终端？未保存的工作可能丢失。', 'Stop these terminals? Unsaved work may be lost.',
                  'Arrêter ces terminaux ? Les modifications non enregistrées seront perdues.')
    question += '\n' + tr('15 秒后将强制结束仍未退出的进程。', 'Remaining processes will be forced to stop after 15 seconds.',
                            'Arrêt forcé après 15 secondes.')
    if not confirm(parent, question + '\n' + '\n'.join(label(s) for s in items)):
        return
    for info in items:
        try:
            host.request(info['id'], 'end')
        except host.ERRORS as exc:
            QMessageBox.warning(parent, heading(), str(exc))


def confirm(parent, text):
    box = QMessageBox(parent)
    box.setWindowTitle(heading())
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    return box.exec() == QMessageBox.StandardButton.Yes


def label(info):
    return info.get('title', '?') + '  #' + info['id'][:6]


def locate(win, info):
    for w in QApplication.topLevelWidgets():
        for idx, group in getattr(w, 'tab_terminals', {}).items():
            for term in group:
                if getattr(getattr(term, '_backend', None), 'sid', None) == info['id'] and (
                        term.is_starting() or term.is_running()):
                    w.showNormal() if w.isMinimized() else w.show()
                    w.raise_()
                    w.activateWindow()
                    w._focus_terminal_tab(idx, preferred=term)
                    return
    if not info.get('attached'):
        win._add_new_tab(tab_name=info['title'], tab_cwd=info['cwd'])
        attach(win.terminal, info)


def manager(win):
    dialog = QDialog(win)
    dialog.setWindowTitle(heading())
    dialog.resize(930, 380)
    layout = QVBoxLayout(dialog)
    tree = QTreeWidget()
    tree.setRootIsDecorated(False)
    tree.setHeaderLabels([heading(), tr('到期', 'Expires', 'Échéance'), tr('运行', 'Uptime', 'Durée'),
                          'CPU', tr('内存', 'Memory', 'Mémoire'), tr('最后输出', 'Last output', 'Dernière sortie')])
    tree.setColumnWidth(0, 320)
    tree.setColumnWidth(1, 150)
    layout.addWidget(tree)
    controls = QHBoxLayout()
    layout.addLayout(controls)
    items = {}
    last = {}

    def selected():
        node = tree.currentItem()
        return items.get(node.data(0, Qt.ItemDataRole.UserRole)) if node else None

    def action(text, fn):
        button = QPushButton(text)
        button.clicked.connect(lambda: fn(selected()) if selected() else None)
        controls.addWidget(button)
        return button

    def take(info):
        dialog.accept()
        locate(win, info)

    def preview(info):
        try:
            lines = host.request(info['id'], 'preview')['lines']
        except host.ERRORS as exc:
            QMessageBox.warning(dialog, heading(), str(exc))
            return
        from PyQt6.QtWidgets import QPlainTextEdit
        from PyQt6.QtGui import QFontDatabase
        box = QDialog(dialog)
        box.setWindowTitle(label(info))
        box.resize(760, 480)
        output = QPlainTextEdit('\n'.join(lines))
        output.setReadOnly(True)
        output.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        output.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        QVBoxLayout(box).addWidget(output)
        box.exec()
        box.deleteLater()

    open_btn = action(tr('接管 / 定位', 'Attach / Locate', 'Reprendre / Localiser'), take)
    preview_btn = action(tr('预览', 'Preview', 'Aperçu'), preview)
    change = action(tr('修改期限', 'Duration', 'Durée'), lambda i: renew(dialog, i['id'], i['ttl']))
    extend = action('+2 h', lambda i: extend_session(dialog, i))
    end = action(tr('结束', 'End', 'Arrêter'), lambda i: end_sessions(dialog, [i]))
    controls.addStretch()
    all_btn = QPushButton(tr('结束全部后台终端…', 'End all detached…', 'Arrêter tous les terminaux détachés…'))
    all_btn.clicked.connect(lambda: end_sessions(dialog, [i for i in items.values() if detached(i)]))
    controls.addWidget(all_btn)

    def enable():
        info = selected()
        valid = bool(info and not info.get('error') and not info.get('ending'))
        for button in (open_btn, preview_btn, change):
            button.setEnabled(valid)
        end.setEnabled(valid and detached(info))
        extend.setEnabled(valid and detached(info) and bool(info['deadline']))
        all_btn.setEnabled(any(detached(item) for item in items.values()))

    def refresh(rows):
        now = time.time()
        nodes = {tree.topLevelItem(n).data(0, Qt.ItemDataRole.UserRole): tree.topLevelItem(n)
                 for n in range(tree.topLevelItemCount())}
        items.clear()
        for i in sorted(rows, key=lambda x: x.get('deadline') or float('inf')):
            sid = i['id']
            items[sid] = i
            node = nodes.pop(sid, None)
            if node is None:
                node = QTreeWidgetItem(tree)
                node.setData(0, Qt.ItemDataRole.UserRole, sid)
            node.setText(0, label(i))
            node.setToolTip(0, i.get('error') or i['cwd'])
            if i.get('error'):
                node.setText(1, tr('连接待恢复', 'Unavailable', 'Indisponible'))
                continue
            node.setText(1, deadline(i))
            if i.get('last_output'):
                node.setText(5, time.strftime('%H:%M:%S', time.localtime(i['last_output'])))
            mins = int((now - i['started']) / 60)
            node.setText(2, f'{mins // 60}h {mins % 60}m')
            if sid in last and 'cpu_time' in i:
                ts, cpu = last[sid]
                node.setText(3, f"{max(0, i['cpu_time'] - cpu) * 100 / max(.01, now - ts):.1f}%")
            if 'rss' in i:
                last[sid] = now, i['cpu_time']
                node.setText(4, f"{i['rss']/1048576:.1f} MiB")
        for node in nodes.values():
            tree.takeTopLevelItem(tree.indexOfTopLevelItem(node))
        enable()
    tree.currentItemChanged.connect(enable)
    tree.itemDoubleClicked.connect(lambda: open_btn.click())
    enable()
    poll(dialog, 'metrics', refresh, 2000)
    dialog.exec()
    dialog.deleteLater()


def detached(item):
    return not (item.get('error') or item.get('attached') or item.get('ending'))


def extend_session(parent, item):
    try:
        host.request(item['id'], 'renew', ttl=7200, extend=True)
    except host.ERRORS as exc:
        QMessageBox.warning(parent, heading(), str(exc))


def poll(parent, op, callback, interval):
    timer = QTimer(parent)
    result = []
    pending = False

    def tick():
        nonlocal pending
        if result:
            pending = False
            timer.setInterval(interval)
            callback(result.pop())
        elif not pending:
            pending = True
            timer.setInterval(100)
            threading.Thread(target=lambda: result.append(list(host.sessions(op))), daemon=True).start()
    timer.timeout.connect(tick)
    timer.start(100)
    tick()


def tray():
    from PyQt6.QtCore import QLockFile
    from PyQt6.QtWidgets import QSystemTrayIcon
    from PyQt6.QtGui import QIcon
    import app_config
    from i18n import set_language
    from utils import app_icon_path
    lock = QLockFile(str(host.private_dir() / 'tray.lock'))
    if not lock.tryLock(1000):
        return
    app = QApplication(['Stellar Terminal'])
    app.setQuitOnLastWindowClosed(False)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        return
    set_language(app_config.read_config().get('language', 'zh'))
    icon = QSystemTrayIcon(QIcon(str(app_icon_path())), app)
    menu = QMenu()
    icon.setContextMenu(menu)
    warned = set()

    def reopen(sid=''):
        try:
            host.spawn(host.original_app() + ['--sessions-open', sid])
        except OSError as exc:
            QMessageBox.warning(None, heading(), str(exc))

    def update(rows):
        if menu.isVisible() or app.activeModalWidget():
            return
        background = [i for i in rows if detached(i)]
        if not background:
            icon.hide()
            app.quit()
            return
        icon.setToolTip(f'{heading()} ({len(background)})')
        menu.clear()
        for i in background:
            group = menu.addMenu(label(i) + '   ' + deadline(i))
            group.addAction(tr('接管', 'Attach', 'Reprendre'), lambda _, x=i: reopen(x['id']))
            group.addAction(tr('修改期限', 'Duration', 'Durée'), lambda _, x=i: renew(None, x['id'], x['ttl']))
            group.addAction(tr('结束…', 'End…', 'Arrêter…'), lambda _, x=i: end_sessions(None, [x]))
            key = i['id'], i['deadline']
            if i['deadline'] and i['deadline'] - time.time() <= 300 and key not in warned:
                warned.add(key)
                icon.showMessage(label(i), tr('即将到期', 'Expires soon', 'Expiration imminente') + ' · ' + deadline(i))
        menu.addSeparator()
        menu.addAction(heading() + '…', lambda: reopen())
        menu.addAction(tr('结束全部后台终端…', 'End all detached…', 'Tout arrêter…'),
                       lambda: end_sessions(None, background))
        icon.show()
    poll(app, 'status', update, 3000)
    app.exec()


def open_requested(win, sid):
    if sid:
        try:
            info = host.request(sid, 'status')
            locate(win, info)
            return
        except host.ERRORS:
            pass
    manager(win)
