"""Opt-in session actions. No host, tray, or network service on ordinary startup."""
import os
import threading
import time
from typing import NamedTuple

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox,
                             QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout)

from i18n import get_language
import session_host as host


def tr(zh, en, fr):
    lang = get_language()
    return zh if lang.startswith('zh') else fr if lang == 'fr' else en


def heading():
    from i18n import t
    return t('sessions.title')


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
    return combo.currentData() if dialog.exec() and not sip.isdeleted(dialog) else None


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
        cwd = next((m['current_cwd'] for m in matches if m and m.get('current_cwd')), item.get('cwd'))
        if isinstance(cwd, str) and os.path.isdir(cwd):
            win.tab_cwds[idx] = cwd
            term.set_working_dir(cwd)
        pane_layout.restore_preferences(term, item)
        name = next((m['tab_name'] for m in matches if m and m.get('tab_name')), item.get('name'))
        if name:
            page._custom_tab_name = name
            win.tab_widget.setTabText(idx, name)
        elif any(matches):
            win.tab_widget.setTabText(idx, next(m['title'] for m in matches if m))
        geometry = item.get('pane_geometry')
        if pane_layout.slots(geometry) > 1:
            pane_layout.apply(win, geometry, restoring=True)
            page = win.tab_widget.widget(idx)
            pane_layout.restore_details(page, item.get('pane_details'))
        for pane, info in zip(pane_layout.workspace_panes(page), matches):
            if info:
                pane._restoring_session = True
                attach(pane, info)
    win.tab_widget.setCurrentIndex(current)
    return True


def attach(term, info):
    cwd = info.get('current_cwd') or info['cwd']
    term.set_working_dir(cwd)
    # Never replay a preset on reattach, including when the host is gone.
    options = dict(sid=info['id'])
    if info.get('lease'):
        options['lease'] = info['lease']
    term.start_process([], cwd=cwd, managed=options)


def bind_frames(term, backend, request):
    bridge = term._signal_bridge

    def replace_frame(frame, done):
        if sip.isdeleted(term) or term._cleaned_up or term._backend is not backend:
            done.set()
            return
        if term._reflow_inflight:
            QTimer.singleShot(20, lambda: replace_frame(frame, done))
            return
        try:
            from session_screen import restore
            with term._screen_lock:
                term.screen, term.stream = restore(frame, term.term_cols, term.term_rows)
                term.screen.process_input_writer = term._forward_process_input
                term._mouse_mode = term.screen._mouse_mode
                term._focus_report_mode = term.screen._focus_report
                term._history_count_cached = term._history_count_locked()
                term._alert_tail = ''
                term._pending_alert_word = None
                term._alert_repaint = None
                term._tracked_mode_gen_seen = term.screen._tracked_mode_gen
            term._update_scrollback_level()
            term._clear_selection()
            term._invalidate_render_cache()
            term.update()
        except Exception as exc:
            backend.stop(detach=True)
            if request is not None:
                term._report_start_failure(request, str(exc))
            term._failed_process_start = None
        finally:
            done.set()

    def on_frame(frame):
        done = threading.Event()
        try:
            bridge.host_frame.emit(frame, done)
        except RuntimeError:
            return
        while not done.wait(.1) and backend.is_running:
            pass

    bridge.host_frame.connect(replace_frame)
    backend.on_frame = on_frame


def start_async(term, backend, request):
    size = term.term_cols, term.term_rows
    bind_frames(term, backend, request)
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
                term._alert_tail = ''
                term._pending_alert_word = None
                term._alert_repaint = None
                term._pressure_ms_per_line = 0.0
            term._update_scrollback_level()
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
            if getattr(term, '_restoring_session', False):
                term._restoring_session = False
                win._restored_hosts = getattr(win, '_restored_hosts', 0) + 1
                win.statusbar.showMessage(tr('已恢复终端', 'Restored terminals', 'Terminaux restaurés')
                                          + f' ({win._restored_hosts})', 10000)
            win._checkpoint_workspace()
            idx = win._find_tab_of_terminal(term)
            if idx is not None:
                mark_tab(win, idx)
    QTimer.singleShot(20, ready)


def tab_hint(terms, worst=None):
    live = [b for term in terms if (b := managed_backend(term))]
    lines = []
    if live:
        lines.append(tr('保活', 'Persistent', 'Persistant') + ' · ' +
                     ', '.join(dict.fromkeys(duration(b.ttl) for b in live)))
    if worst is not None:
        lines.append(worst.scrollback_tooltip())
    return '\n'.join(lines)


def mark_tab(win, idx):
    from PyQt6.QtGui import QIcon
    terms = win.tab_terminals.get(idx, [])
    marked = not win.tab_widget.tabIcon(idx).isNull()
    persistent = any(managed_backend(t) for t in terms)
    # A split can carry a pressure badge into or out of an unpinned tab.
    if terms and (persistent or marked or getattr(win.tab_widget.widget(idx), '_scrollback_level', 0)
                  or any(t.scrollback_level() for t in terms)):
        win._on_scrollback_pressure(terms[0])
    if not persistent:
        if marked:
            win.tab_widget.setTabIcon(idx, QIcon())
        return
    if marked:
        return
    win.tab_widget.setTabIcon(idx, persistence_pin())


def persistence_pin():
    """Use a separate shape for persistence so activity dots remain distinct."""
    from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap
    pix = QPixmap(48, 48)
    pix.setDevicePixelRatio(3)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(8, 8)
    painter.rotate(40)
    pin = QPainterPath()
    pin.addRoundedRect(-4, -7, 8, 2, 0.9, 0.9)
    pin.moveTo(-2.4, -5)
    pin.lineTo(-2.8, -1)
    pin.quadTo(-5, 0, -5, 2)
    pin.lineTo(-0.85, 2)
    pin.lineTo(-0.65, 6)
    pin.lineTo(0, 8)
    pin.lineTo(0.65, 6)
    pin.lineTo(0.85, 2)
    pin.lineTo(5, 2)
    pin.quadTo(5, 0, 2.8, -1)
    pin.lineTo(2.4, -5)
    pin.closeSubpath()
    painter.fillPath(pin, QColor('#8193c5'))
    painter.end()
    return QIcon(pix)


def session_dot(color='#31c998'):
    from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
    pix = QPixmap(32, 32)
    pix.setDevicePixelRatio(2)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(4, 4, 8, 8)
    painter.end()
    return QIcon(pix)


def project_key(cwd):
    return os.path.normcase(os.path.realpath(cwd))


def project_options(cwd, name='Shell'):
    import app_config
    settings = app_config.read_config().get('project_background', {})
    if cwd and isinstance(settings, dict):
        return preset_options(dict(name=name, background_seconds=settings.get(project_key(cwd))), cwd)


def set_project(parent, cwd, enabled):
    import app_config
    current = project_options(cwd) or {}
    ttl = choose(parent, current.get('ttl', host.DEFAULT_TTL)) if enabled else None
    if enabled and ttl is None:
        return

    def apply(config):
        settings = config.setdefault('project_background', {})
        if not isinstance(settings, dict):
            settings = config['project_background'] = {}
        if enabled:
            settings[project_key(cwd)] = ttl
        else:
            settings.pop(project_key(cwd), None)
    if not app_config.update_config_with(apply):
        QMessageBox.warning(parent, heading(), tr('保存失败', 'Cannot save', 'Échec de sauvegarde'))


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


class StartOptionsButton(QPushButton):
    """Keep the menu target wide enough without a full-height split line."""

    _pointer_inside = False

    def enterEvent(self, event):
        self._pointer_inside = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._pointer_inside = False
        self.update()
        super().leaveEvent(event)

    def eventFilter(self, obj, event):
        # After Esc Qt can leave both siblings marked underMouse. Entering
        # Start or leaving the whole group ends the arrow hover unambiguously.
        if ((event.type() == QEvent.Type.Enter and isinstance(obj, QPushButton))
                or (event.type() == QEvent.Type.Leave and obj is self.parentWidget())):
            self._pointer_inside = False
        if event.type() in (QEvent.Type.Enter, QEvent.Type.Leave, QEvent.Type.Show, QEvent.Type.Hide):
            self.update()
        return super().eventFilter(obj, event)

    def paintEvent(self, event):
        from PyQt6.QtCore import QPointF
        from PyQt6.QtGui import QPainter, QPalette, QPen
        from PyQt6.QtWidgets import QStyle, QStyleOptionButton, QStylePainter

        option = QStyleOptionButton()
        self.initStyleOption(option)
        # Match the primary button's hover fill across the seam.
        if self.parentWidget().underMouse():
            option.state |= QStyle.StateFlag.State_MouseOver
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        # The popup takes pointer focus until it closes.
        if not (self._pointer_inside or self.menu().isVisible()):
            painter.end()
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(self.palette().color(QPalette.ColorRole.ButtonText), 1.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        x, y = self.width() / 2, self.height() / 2
        painter.drawPolyline(QPointF(x - 2.5, y - 1.25), QPointF(x, y + 1.25), QPointF(x + 2.5, y - 1.25))
        painter.end()


def setup_session_controls(win):
    from PyQt6.QtWidgets import QSizePolicy, QWidget
    win.start_group = QWidget()
    row = QHBoxLayout(win.start_group)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(0)
    row.addWidget(win.start_btn)
    win.start_options = StartOptionsButton()
    win.start_options.setObjectName('startOptions')
    win.start_options.setFixedWidth(16)
    menu = QMenu(win.start_options)
    win.start_options.setMenu(menu)
    menu.installEventFilter(win.start_options)
    win.ordinary_action = menu.addAction('', lambda: win._start_session(manual=True, ordinary=True))
    win.persistent_action = menu.addAction('', lambda: create(win, preset=True))
    # Qt can give the text button and the empty menu button different
    # size hints. Let both fill the same row across fonts and styles.
    for button in (win.start_btn, win.start_options):
        policy = button.sizePolicy()
        policy.setVerticalPolicy(QSizePolicy.Policy.Minimum)
        button.setSizePolicy(policy)
    row.addWidget(win.start_options)
    win.start_btn.installEventFilter(win.start_options)
    win.start_group.installEventFilter(win.start_options)
    win.background_btn = QPushButton()
    win.background_btn.setObjectName('backgroundTerminals')
    win.background_btn.clicked.connect(lambda: open_background(win))
    win._session_summary = (0, '', False, False)
    refresh_session_controls(win)


def refresh_session_controls(win):
    win.ordinary_action.setText(tr('本次普通启动', 'Start without persistence', 'Démarrer sans persistance'))
    win.persistent_action.setText(tr('保活启动…', 'Start persistent session…', 'Démarrer en mode persistant…'))
    options = tr('选择启动方式', 'Choose start mode', 'Choisir le mode de démarrage')
    win.start_options.setToolTip(options)
    win.start_options.setAccessibleName(options)
    win.start_btn.setToolTip(tr('按预设和目录设置启动', 'Start using preset and folder settings',
                                'Démarrer selon le préréglage et le dossier'))
    show_session_summary(win, *win._session_summary)


def show_session_summary(win, count, resources, unknown, expiring=False):
    win._session_summary = count, resources, unknown, expiring
    number = (f'{count}+' if count else '?') if unknown else str(count)
    text = tr('后台终端', 'Background', 'Arrière-plan') + ' · ' + number
    hint = heading() + ' · ' + number + resources
    if unknown:
        hint += '\n' + tr('部分终端暂时无法连接', 'Some terminals are unreachable', 'Certains terminaux sont injoignables')
    button = win.background_btn
    if expiring:
        hint += '\n' + tr('有终端将在 5 分钟内到期', 'A terminal expires within 5 minutes',
                          'Un terminal expire dans les 5 minutes')
    if bool(button.property('expiring')) != expiring:
        button.setProperty('expiring', expiring)
        button.style().unpolish(button)
        button.style().polish(button)
        button.update()
    button.setText(text)
    visible = bool(count or unknown)
    action = getattr(win, '_background_action', None)
    if action is not None:
        action.setVisible(visible)
    if action is None or action not in win.main_toolbar.actions():
        button.setVisible(visible)
    button.setToolTip(hint)
    if hasattr(win, 'session_status'):
        win.session_status.setText(text + resources)
        win.session_status.setToolTip(hint)


def quick_attach(win, snapshot):
    # Recheck ownership off the UI thread. A session can detach again with
    # the same ID while the menu is open, invalidating the original lease.
    expected = {row['id']: (row.get('lease'), row.get('detached_at')) for row in snapshot}

    def review(rows):
        targets = [r for r in rows if detached(r) and r['id'] in expected
                   and expected[r['id']] == (r.get('lease'), r.get('detached_at'))]
        if targets:
            attach_group(win, targets, len(expected) - len(targets))
        else:
            win.statusbar.showMessage(tr('后台终端状态已变化，请重新选择',
                                         'Background sessions changed. Please select again.',
                                         'Les sessions ont changé. Sélectionnez à nouveau.'), 6000)

    read_sessions(win, expected, review)


def background_menu(win, rows):
    from collections import Counter
    from html import escape

    class BackgroundMenu(QMenu):
        def mousePressEvent(self, event):
            if event.button() == Qt.MouseButton.RightButton:
                self.pressed_row = self.actionAt(event.pos())
                event.accept()
                return
            super().mousePressEvent(event)

        def mouseReleaseEvent(self, event):
            if event.button() != Qt.MouseButton.RightButton:
                super().mouseReleaseEvent(event)
                return
            event.accept()
            action = self.actionAt(event.pos())
            if action in targets and action == getattr(self, 'pressed_row', None):
                row = targets[action]
                self.close()
                # A right click should never silently stop even an idle shell.
                end_sessions(win, [row], review=True)

    targets = {}
    menu = BackgroundMenu(win.background_btn)
    menu.setToolTipsVisible(True)
    now = time.time()
    recent = sorted(rows, key=lambda r: (not r.get('favorite'), -(r.get('detached_at') or 0), r['id']))
    visible = recent[:8]
    metrics = menu.fontMetrics()

    def caption(row):
        program = row.get('tab_name') or row.get('program') or row.get('title') or '?'
        folder = os.path.basename(os.path.normpath(row.get('cwd') or os.sep))
        name = ' · '.join(dict.fromkeys(filter(None, (program, folder))))
        return metrics.elidedText(' '.join(name.split()), Qt.TextElideMode.ElideMiddle, 300)

    names = [caption(r) for r in visible]
    counts = Counter(names)
    icons = {False: session_dot(), True: session_dot('#ffab47')}

    for row, name in zip(visible, names):
        duplicate = counts[name] > 1
        if row.get('favorite'):
            name = '★ ' + name
        if duplicate:
            name += '  #' + row['id'][:6]
        mins = max(0, int((now - row.get('started', now)) / 60))
        elapsed = f'{mins // 60}h {mins % 60}m' if mins >= 60 else f'{mins}m' if mins else '<1m'
        left = effective_deadline(row)
        soon = bool(left and left - now <= 300)
        suffix = tr('即将到期', 'Expiring', 'Expire bientôt') if soon else elapsed
        action = menu.addAction(icons[soon], name.replace('&', '&&') + '\t' + suffix)
        action.setIconVisibleInMenu(True)
        ram = f"{row['rss'] / 1048576:.0f} MiB" if 'rss' in row else '—'
        details = [row.get('title', ''), row.get('cwd', ''),
                   tr('已运行', 'Uptime', 'Durée') + ' ' + elapsed + ' · ' + deadline(row),
                   f"CPU {row.get('cpu_percent', '—')} · {ram}"]
        targets[action] = row
        details.append(tr('右键结束…', 'Right-click to stop…', 'Clic droit pour arrêter…'))
        action.setToolTip('<qt>' + '<br>'.join(escape(s) for s in details) + '</qt>')
        action.triggered.connect(lambda _, r=row: quick_attach(win, [r]))
    menu.addSeparator()
    if len(recent) > 1:
        menu.addAction(tr('全部接管', 'Attach all', 'Tout reprendre') + f' ({len(recent)})',
                       lambda: quick_attach(win, recent))
    manage = (tr('查看全部', 'View all', 'Tout afficher') + f' ({len(recent)})…' if len(recent) > 8 else
              tr('管理后台终端…', 'Manage background terminals…', 'Gérer les terminaux…'))
    menu.addAction(manage, lambda: manager(win))
    return menu


def open_background(win):
    rows = QApplication.instance()._session_usage.rows
    if not rows:
        manager(win)
        return
    # Freeze actions and their targets until dismissal, even across polls.
    menu = background_menu(win, rows)
    menu.aboutToHide.connect(menu.deleteLater)
    button = win.background_btn
    menu.popup(button.mapToGlobal(button.rect().bottomLeft()))


class SessionUsage:
    def __init__(self):
        self.previous = {}
        self.rows = []

    def sample(self, rows):
        now = time.monotonic()
        active = [dict(i) for i in rows if detached(i)]
        self.rows = active
        current = {}
        cpu = []
        for i in active:
            if 'cpu_time' not in i:
                continue
            key = i['id'], i.get('lease')
            current[key] = now, i['cpu_time']
            if key in self.previous:
                ts, before = self.previous[key]
                cpu.append(100 * max(0, i['cpu_time'] - before) / max(.01, now - ts))
                i['cpu_percent'] = f'{cpu[-1]:.0f}%'
        self.previous = current
        resources = ''
        if active:
            percent = f'{sum(cpu):.0f}%' if len(cpu) == len(active) else '—'
            memory = (f"{sum(i['rss'] for i in active) / 1048576:.0f} MiB"
                      if all('rss' in i for i in active) else '—')
            resources = f'   CPU {percent} · {memory}'
        expiring = any(effective_deadline(i) and effective_deadline(i) - time.time() <= 300 for i in active)
        return len(active), resources, any(i.get('error') for i in rows), expiring


def install_session_status(win):
    win.session_status = QPushButton()
    win.session_status.setObjectName('sessionStatus')
    win.session_status.setCursor(Qt.CursorShape.PointingHandCursor)
    win.session_status.clicked.connect(lambda: manager(win))
    win.statusbar.addPermanentWidget(win.session_status)
    app = QApplication.instance()
    if not hasattr(app, '_session_usage'):
        app._session_usage = SessionUsage()
        app._session_summary = (0, '', False, False)

        def windows():
            return [w for w in app.topLevelWidgets() if hasattr(w, 'session_status')]

        def update(rows):
            summary = app._session_usage.sample(rows)
            if app._session_summary == summary:
                return
            app._session_summary = summary
            for w in windows():
                show_session_summary(w, *app._session_summary)

        app._publish_session_summary = update

        def active():
            if getattr(app, '_manager_sampling', False):
                return False
            if not any(w.isVisible() and not w.isMinimized() for w in windows()):
                return False
            if host.directory().is_dir():
                watcher = app._session_watcher
                if not watcher.directories():
                    watcher.addPath(str(host.directory()))
                return True
            if app._session_summary != (0, '', False, False):
                update([])
            return False

        # Share a single asynchronous scan across windows. No host or service
        # is started by the UI, and no metrics are read for hidden windows.
        app._refresh_sessions = poll(app, 'metrics', update, 3000, active=active)
        app.applicationStateChanged.connect(lambda _: app._refresh_sessions())
        from PyQt6.QtCore import QFileSystemWatcher
        app._session_watcher = QFileSystemWatcher(app)
        app._session_watcher.directoryChanged.connect(
            lambda _: app._refresh_sessions() if not app._session_usage.rows else None)
    show_session_summary(win, *app._session_summary)


def context_menu(win, button, preset):
    def show(point):
        menu = QMenu(win)
        populate(menu, win, preset=preset)
        menu.exec(button.mapToGlobal(point))
        menu.deleteLater()
    button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    button.customContextMenuRequested.connect(show)


def job_args(cmd):
    if not cmd.strip():
        return []
    if os.name != 'nt':
        import shlex
        return shlex.split(cmd)
    import ctypes
    split = ctypes.windll.shell32.CommandLineToArgvW
    split.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    split.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argc = ctypes.c_int()
    argv = split(cmd.strip(), ctypes.byref(argc))
    if not argv:
        raise ValueError('Invalid command')
    try:
        return argv[:argc.value]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


def run_job(win, cwd):
    from PyQt6.QtWidgets import QInputDialog
    cmd, ok = QInputDialog.getText(win, heading(), tr(
        '直接运行程序和参数，进程退出后自动回收（不经过 Shell）',
        'Program and arguments. Stops on exit. No shell expansion.',
        'Programme et arguments. Arrêt à la sortie, sans shell.'))
    try:
        args = job_args(cmd) if ok else []
    except ValueError as exc:
        QMessageBox.warning(win, heading(), str(exc))
        return
    if not args or not args[0]:
        return
    ttl = choose(win)
    if ttl is None:
        return
    title = os.path.basename(args[0]) + ' · ' + os.path.basename(cwd)
    win._add_new_tab(tab_name=title, tab_cwd=cwd)
    win.terminal.start_process(args, cwd=cwd, managed=dict(title=title, ttl=ttl))


def resume_by_id(win):
    from PyQt6.QtWidgets import QInputDialog
    import app_config
    import re
    cwd = (win.terminal.get_cwd() if win.terminal else None) or win._window_cwd
    key = project_key(cwd)
    config = app_config.read_config().get('codex_resume_ids', {})
    ids = config.get(key) if isinstance(config, dict) else []
    valid = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
    ids = [s for s in ids if isinstance(s, str) and valid.fullmatch(s)] if isinstance(ids, list) else []
    value, ok = QInputDialog.getItem(win, 'Codex', tr(
        '选择或粘贴会话 ID（此目录记住最近 10 个）', 'Session ID (last 10 saved here)',
        'ID de session (10 derniers mémorisés ici)'), ids, 0, True)
    if not ok:
        return
    value = value.strip().lower()
    if not valid.fullmatch(value):
        QMessageBox.warning(win, 'Codex', tr('会话 ID 无效', 'Invalid session ID', 'ID invalide'))
        return
    def save(c):
        if not isinstance(c.get('codex_resume_ids'), dict):
            c['codex_resume_ids'] = {}
        c['codex_resume_ids'][key] = [value] + [x for x in ids if x != value][:9]
    app_config.update_config_with(save)
    resume_codex(win, value, cwd)


def resume_codex(win, session_id=None, cwd=None):
    from dialogs import get_terminal_shell
    cwd = cwd or (win.terminal.get_cwd() if win.terminal else None) or win._window_cwd
    if session_id:
        from uuid import UUID
        session_id = str(UUID(session_id))
        for window in QApplication.topLevelWidgets():
            for idx, group in getattr(window, 'tab_terminals', {}).items():
                for pane in group:
                    if getattr(pane, '_resume_id', None) == session_id and (pane.is_starting() or pane.is_running()):
                        window.show()
                        window.raise_()
                        window.activateWindow()
                        window._focus_terminal_tab(idx, preferred=pane)
                        return
    win._add_new_tab(tab_name='Codex', tab_cwd=cwd)
    win.terminal._resume_id = session_id
    command = 'codex resume' + (' ' + session_id if session_id else '')
    win.terminal.start_process([get_terminal_shell()], cwd=cwd, preset_commands=[command])


def persistence_actions(menu, win, term, suffix=''):
    current = getattr(term, "_backend", None)
    if current is None:
        return
    if managed_backend(term):
        menu.addAction(tr('关闭保活（关闭时结束）', 'Disable Persistence (end on close)',
                          'Désactiver la persistance (arrêt à la fermeture)') + suffix,
                       lambda: end_on_close(win, term, current))
        menu.addAction(tr('修改期限', 'Duration', 'Durée') + ' · ' + duration(current.ttl) + '…' + suffix,
                       lambda: renew(win, current.sid, current.ttl, current))
    elif term.is_running() and not term.is_starting():
        action = menu.addAction(tr('开启保活…', 'Enable Persistence…', 'Activer la persistance…') + suffix,
                                lambda: enable_persistence(win, term, current))
        action.setEnabled(not getattr(term, '_switching_host', False))


def populate(menu, win, *, preset=False, term=None, shortcut=False, panes=()):
    if len(panes) > 1 and any(p.is_running() for p in panes):
        from i18n import t
        sub = menu.addMenu(tr('分屏保活', 'Pane Persistence', 'Persistance des volets'))
        for n, pane in enumerate(panes, 1):
            label = t('tab.numbered_split', n=n)
            if pane.get_split_label():
                label += ' · ' + pane.get_split_label().replace('&', '&&')
            persistence_actions(sub, win, pane, ' · ' + label)
    elif term is not None:
        persistence_actions(menu, win, term)
    menu.addAction(create_text(), lambda: create(win, preset))

    def active_folder():
        current = term if term is not None else win.terminal
        if current is not None and (sip.isdeleted(current) or getattr(current, '_ssh_recovery', None)):
            return None
        return (current.get_cwd() if current else None) or win._window_cwd

    def one_job():
        cwd = active_folder()
        if cwd and os.path.isdir(cwd):
            run_job(win, cwd)

    if not preset:
        job = menu.addAction(tr('运行单个任务，退出后回收…', 'Run until exit…', 'Exécuter jusqu’à la sortie…'), one_job)
        menu.aboutToShow.connect(lambda: job.setEnabled(bool(active_folder())))
    project = menu.addMenu(tr('此目录新建终端', 'New terminals here', 'Nouveaux terminaux ici'))

    def project_menu():
        project.clear()
        cwd = active_folder()
        if not cwd or not os.path.isdir(cwd):
            project.addAction(tr('无本地目录', 'No local folder', 'Aucun dossier local')).setEnabled(False)
            return
        project.addAction(cwd.replace('&', '&&')).setEnabled(False)
        opt = project_options(cwd)
        normal = project.addAction(tr('普通终端', 'Ordinary', 'Normal'), lambda: set_project(win, cwd, False))
        keep = project.addAction((duration(opt['ttl']) if opt else heading()) + '…',
                                 lambda: set_project(win, cwd, True))
        for action, checked in ((normal, not opt), (keep, bool(opt))):
            action.setCheckable(True)
            action.setChecked(checked)
    project.aboutToShow.connect(project_menu)
    if not preset:
        submenu = menu.addMenu(tr('新建保活分屏', 'Persistent split', 'Volet persistant'))
        submenu.addAction(tr('左右', 'Side by side', 'Côte à côte'),
                          lambda: create(win, split=win._split_current_tab))
        submenu.addAction(tr('上下', 'Stacked', 'Superposés'),
                          lambda: create(win, split=win._split_vertical_current_terminal))
    if shortcut:
        win._shortcut_menu_action(menu, 'background_sessions', 'sessions.title')
    else:
        menu.addAction(heading() + '…', lambda: manager(win))
    if not preset and term is None:
        from session_update import last_report
        menu.addAction(tr('升级恢复报告…', 'Update recovery report…', 'Rapport de reprise…'), lambda: last_report(win))
        menu.addAction(tr('选择 Codex 对话继续…', 'Resume a Codex conversation…', 'Reprendre une conversation Codex…'),
                       lambda: resume_codex(win))
        menu.addAction(tr('按 ID 恢复 Codex…', 'Resume Codex by ID…', 'Reprendre Codex par ID…'),
                       lambda: resume_by_id(win))
    menu.addSeparator()


def persistence_changed(win, term, backend):
    win = getattr(term, '_owner_window', None) or win
    if sip.isdeleted(win):
        return
    idx = win._find_tab_of_terminal(term)
    if idx is not None:
        mark_tab(win, idx)
    win._checkpoint_workspace()
    message = (tr('已开启保活', 'Persistence enabled', 'Persistance activée') + ' · ' + duration(backend.ttl)
               if backend.keep else tr('已关闭保活，关闭时结束', 'Will end on close', 'Arrêt à la fermeture'))
    win.statusbar.showMessage(message, 5000)


def end_on_close(win, term, backend):
    if not sip.isdeleted(term) and term._backend is backend and backend.keep:
        try:
            backend.set_persistence(None)
        except OSError as exc:
            QMessageBox.warning(win, heading(), tr('无法关闭保活', 'Cannot disable persistence',
                                                   'Désactivation impossible') + '\n' + str(exc))
            return
        persistence_changed(win, term, backend)


def enable_persistence(win, term, old):
    def current():
        return (not sip.isdeleted(term) and term._backend is old and not term._cleaned_up
                and old.is_running)

    if not current() or getattr(term, '_switching_host', False):
        return
    hosted = isinstance(old, host.ManagedBackend)
    if hosted and not old.can_toggle:
        QMessageBox.information(win, heading(), tr(
            '旧版宿主不支持重新开启保活。当前任务仍在运行。',
            'This older host cannot re-enable persistence. The task is still running.',
            'Cet ancien hôte ne peut pas réactiver la persistance. La tâche continue.'))
        return
    ttl = choose(win, old.ttl if hosted else host.DEFAULT_TTL)
    if ttl is None or not current():
        return
    term._switching_host = True
    win.statusbar.showMessage(tr('正在开启保活…', 'Enabling persistence…', 'Activation…'), 10000)

    def failed(error):
        term._switching_host = False
        if current():
            parent = getattr(term, '_owner_window', None) or win
            if not sip.isdeleted(parent):
                QMessageBox.warning(parent, heading(), tr('无法开启保活', 'Cannot enable persistence',
                                                           'Activation impossible') + '\n' + str(error))

    if hosted:
        try:
            old.set_persistence(ttl)
        except OSError as exc:
            failed(exc)
            return
        term._switching_host = False
        persistence_changed(win, term, old)
        return

    # Prepare the runtime before pausing the PTY. Until the commit packet the
    # host owns only a duplicate descriptor and cannot consume or kill the job.
    import psutil
    from session_screen import snapshot
    from terminal_sequences import TerminalSequenceBuffer
    cwd = term.get_cwd() or win._window_cwd
    idx = win._find_tab_of_terminal(term)
    new = host.ManagedBackend(title=win.tab_widget.tabText(idx) if idx is not None else 'Shell', ttl=ttl)
    errors = []
    exit_fd = None

    def run(work, after):
        def worker():
            try:
                work()
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                QTimer.singleShot(15, poll)
            elif not current():
                abort()
            elif errors:
                abort(errors[0])
            else:
                after()
        QTimer.singleShot(15, poll)

    def abort(error=None):
        if exit_fd is not None:
            os.close(exit_fd)
        if new.channel is not None:
            new.channel.close()
        if current() and getattr(old, '_handoff', False):
            old.resume_reader()
        failed(error)

    def pause():
        try:
            old.pause_reader()
        except OSError as exc:
            abort(exc)
            return
        QTimer.singleShot(10, transfer)

    def transfer():
        nonlocal exit_fd
        if not current():
            abort()
            return
        if old._reader_thread.is_alive() or term._reflow_inflight:
            QTimer.singleShot(10, transfer)
            return
        try:
            pid = old._child_pid
            created = psutil.Process(pid).create_time()
            screen = term.screen
            if term._sequence_buffer._discard:
                raise OSError('Incomplete terminal sequence')
            adoption = dict(adopt=pid, created=created,
                            partial=list(term._utf8_decoder.getstate()[0]),
                            escape=''.join(term._sequence_buffer._pending))
            fd = os.dup(old._master_fd)
            try:
                read_fd, exit_fd = os.pipe()
            except OSError:
                os.close(fd)
                raise
        except Exception as exc:
            abort(exc)
            return

        def attach():
            try:
                # Large scrollback can take longer to encode than a UI frame.
                with term._screen_lock:
                    adoption['frame'] = snapshot(screen)
                if not new.start([], cwd, *adoption['frame']['size'], adoption=adoption, handles=(fd, read_fd)):
                    raise OSError(new.start_error)
            finally:
                os.close(fd)
                os.close(read_fd)
        run(attach, commit)

    def commit():
        # Never discard queued input (including a partially written paste).
        with old._write_lock:
            busy = (getattr(term, '_native_paste_process', None) is not None
                    or getattr(term, '_native_paste_queue', None)
                    or getattr(term, '_native_paste_dispatching', False)
                    or (old._input_writer is not None and not old._input_writer.flush(0)))
            committed = not busy and new.transmit(b'A')
        if not committed:
            abort(tr('输入尚未完成或宿主已断开，请重试。', 'Pending input or disconnected host. Try again.',
                     'Saisie en cours ou hôte déconnecté. Réessayez.'))
            return
        new.on_output, new.on_exit = old.on_output, old.on_exit
        term._backend = new
        term._utf8_decoder.reset()
        term._sequence_buffer = TerminalSequenceBuffer()
        old.release_master(exit_fd)
        bind_frames(term, new, None)
        term._update_pty_size()
        new.listen()
        term._switching_host = False
        from mobile_terminal import terminal_promoted
        terminal_promoted(term, old)
        persistence_changed(win, term, new)

    run(new.prepare, pause)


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
    if sip.isdeleted(box) or [b for t in panes if (b := managed_backend(t))] != active:
        return False
    if box.clickedButton() is end:
        for b in active:
            b.end_on_cleanup = True
        return True
    return box.clickedButton() is keep


def effective_deadline(info):
    return min(filter(None, (info.get('deadline'), info.get('idle_deadline'))), default=None)


def deadline(info):
    ts = effective_deadline(info)
    if info.get('ending'):
        return tr('结束中', 'Stopping', 'Arrêt en cours')
    if info.get('attached'):
        return tr('前台', 'Attached', 'Actif')
    if info.get('auto_idle') and not info.get('idle_deadline'):
        return tr('旧版宿主 · 回收时间未知', 'Older host · cleanup time unknown', 'Ancien hôte · délai inconnu')
    if not ts:
        return duration(0)
    stamp = time.strftime('%m-%d %H:%M', time.localtime(ts))
    if ts == info.get('idle_deadline'):
        return tr('空闲回收', 'Idle cleanup', 'Arrêt automatique') + ' ' + stamp
    return stamp


def run_requests(parent, jobs, success=None, *, skipped=0):
    # Snapshot targets before starting work. Qt objects stay on the GUI thread.
    if not jobs:
        return
    results = []
    errors = []
    failed = []

    stopping = all(op in ('end', 'force') for _, op, _ in jobs)
    busy = getattr(parent, 'mark_stopping', None)
    if stopping and busy:
        busy(jobs, True)

    def send(job):
        sid, op, args = job
        try:
            if op == 'end' and 'revision' not in args:
                live = host.request(sid, 'status', lease=args['lease'])
                if live['deadline'] != args['expected']:
                    raise OSError('Deadline changed. Review before stopping.')
            return host.request(sid, op, **args), None
        except host.ERRORS as exc:
            return None, f'#{sid[:6]} · {exc}'

    def work():
        if stopping and len(jobs) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
                replies = list(pool.map(send, jobs))
        else:
            replies = map(send, jobs)
        for job, (reply, error) in zip(jobs, replies):
            if error:
                failed.append(job)
                errors.append(error)
            else:
                results.append(reply)

    def finish():
        if worker.is_alive():
            QTimer.singleShot(50, finish)
            return
        if parent is not None and sip.isdeleted(parent):
            return
        if jobs[0][1] == 'renew':
            refresh = getattr(parent, '_refresh_sessions', None)
            if refresh:
                refresh()
            affected = [r['id'][:6] for r in results if isinstance(r, dict) and r.get('auto_idle')]
            if affected:
                QMessageBox.warning(parent, heading(), tr(
                    '旧版宿主已续时，但空闲回收仍然有效。请在「更多」中取消自动回收或重新接管。',
                    'Older host extended the deadline but idle cleanup is still on. Disable it under More or reattach.',
                    'Ancien hôte : arrêt automatique toujours actif. Désactivez-le dans Plus ou reprenez la session.')
                    + '\n#' + ', #'.join(affected))
        if success:
            if errors:
                QMessageBox.warning(parent, heading(), '\n'.join(errors))
            else:
                success(results[0])
            return
        def retry():
            if failed[0][1] == 'end':
                def review(rows):
                    current = [i for i in rows if detached(i) and i['id'] in ids]
                    if current:
                        end_sessions(parent, current, review=True)
                    else:
                        QMessageBox.information(parent, heading(), tr('没有可结束的后台任务', 'No detached tasks', 'Aucune tâche détachée'))
                ids = {sid for sid, _, _ in failed}
                read_sessions(parent, ids, review)
            else:
                run_requests(parent, failed)
        if stopping and busy:
            busy(jobs, False)
        if stopping:
            if results or failed:
                for target in (parent, QApplication.instance()):
                    refresh = getattr(target, '_refresh_sessions', None)
                    if refresh:
                        refresh()
            batch_result(parent, len(results), errors, skipped, retry, stopping=True)
        else:
            batch_result(parent, len(results), errors, skipped, retry)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    QTimer.singleShot(50, finish)


def read_sessions(parent, ids, callback):
    rows = []
    def work():
        for sid in ids:
            try:
                rows.append(host.request(sid, 'metrics'))
            except host.ERRORS:
                continue

    def finish():
        if parent is not None and sip.isdeleted(parent):
            return
        if worker.is_alive():
            QTimer.singleShot(60, finish)
        else:
            callback(rows)
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    QTimer.singleShot(60, finish)


def batch_result(parent, count, errors, skipped, retry, *, stopping=False):
    # An end response acknowledges the request. Only the host can confirm exit.
    title = tr('已请求结束', 'Stop requested', 'Arrêt demandé') if stopping else tr('成功', 'Succeeded', 'Réussi')
    summary = (title + f' {count}  ·  '
               + tr('失败', 'Failed', 'Échec') + f' {len(errors)}  ·  '
               + tr('跳过', 'Skipped', 'Ignoré') + f' {skipped}')
    if hasattr(parent, 'session_result'):
        parent.session_result.setText(summary)
    elif hasattr(parent, 'statusbar'):
        parent.statusbar.showMessage(summary, 12000)
    elif not errors and count + skipped > 1:
        QMessageBox.information(parent, heading(), summary)
    if errors:
        box = QMessageBox(parent)
        # Cocoa can dereference the destroyed parent inside the native
        # alert loop, before exec() returns to our deletion guard.
        if hasattr(box, 'setOption'):
            box.setOption(QMessageBox.Option.DontUseNativeDialog)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(heading())
        box.setText(summary)
        box.setInformativeText('\\n'.join(errors[:8]))
        button = box.addButton(tr('重试失败项', 'Retry failed', 'Réessayer les échecs'), QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Close))
        box.exec()
        # Closing the parent during exec() also destroys the message box.
        if sip.isdeleted(box):
            return
        requested = box.clickedButton() == button
        box.deleteLater()
        if requested and not getattr(parent, '_closing_in_progress', False):
            retry()


def renew(parent, sid, ttl, backend=None, *, lease=None, expected=None):
    value = choose(parent, ttl)
    if value is None or value == ttl:
        return
    if lease and value and (not expected or expected > time.time() + value):
        if not confirm(parent, tr('缩短剩余期限至 ', 'Shorten remaining time to ', 'Réduire la durée à ') + duration(value) + '？'):
            return

    def updated(_):
        if backend:
            backend.ttl = value
        for window in QApplication.topLevelWidgets():
            for index, panes in getattr(window, 'tab_terminals', {}).items():
                for pane in panes:
                    active = managed_backend(pane)
                    if active and active.sid == sid:
                        active.ttl = value
                        mark_tab(window, index)
    run_requests(parent, [(sid, 'renew', dict(ttl=value, lease=lease, expected=expected))], updated)


def notify_background(win):
    if sip.isdeleted(win) or not host.directory().is_dir():
        return

    def check():
        pending = [s for s in host.sessions() if detached(s)]
        lost = sum(i['outcome'] == 'lost' for i in host.recent_exits())
        count.append((len(pending), lost))
    count = []
    def report():
        if sip.isdeleted(win):
            return
        if not count:
            QTimer.singleShot(200, report)
        else:
            pending, lost = count[0]
            if pending or lost:
                msg = f'{heading()} ({pending})'
                if lost:
                    msg += ' · ' + tr('近 24 小时失联', 'Lost in 24 h', 'Perdus sur 24 h') + f' ({lost})'
                win.statusbar.showMessage(msg, 10000)
    threading.Thread(target=check, daemon=True).start()
    QTimer.singleShot(300, report)


def end_sessions(parent, items, *, idle_only=False, review=False):
    if not items:
        return
    question = tr('确认结束以下终端？未保存的工作可能丢失。', 'Stop these terminals? Unsaved work may be lost.',
                  'Arrêter ces terminaux ? Les modifications non enregistrées seront perdues.')
    question += '\n' + tr('15 秒后将强制结束仍未退出的进程。', 'Remaining processes will be forced to stop after 15 seconds.',
                            'Arrêt forcé après 15 secondes.')
    if idle_only or (not review and len(items) == 1 and items[0].get('idle_verified')):
        picked = [i for i in items if i.get('idle_verified') and detached(i)]
        idle_only = True
    elif len(items) == 1:
        i = items[0]
        detail = f"{label(i)} · {i.get('program', '')} · {state(i)} · {deadline(i)}"
        if not confirm(parent, question + '\n' + detail):
            return
        picked = items
    else:
        picked = choose_end_targets(parent, items, question)
        if not picked:
            return
    run_requests(parent, [(i['id'], 'end', dict(host.end_args(i), idle_only=idle_only)) for i in picked],
                 skipped=len(items) - len(picked))


def choose_end_targets(parent, items, question):
    from PyQt6.QtWidgets import QListWidget, QListWidgetItem
    dialog = QDialog(parent)
    dialog.setWindowTitle(heading())
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(question))
    layout.addWidget(QLabel(tr('默认不选择任务。空闲状态由提示符推测，请核对后再结束。',
                               'Nothing selected by default. Review inferred idle shells before stopping.',
                               'Aucune sélection par défaut. Vérifiez les shells présumés inactifs.')))
    idle = QPushButton(tr('选择空闲终端', 'Select idle terminals', 'Sélectionner les terminaux inactifs'))
    idle.setAutoDefault(False)
    layout.addWidget(idle)
    view = QListWidget()
    layout.addWidget(view)
    for i in items:
        node = QListWidgetItem(f"{label(i)} · {i.get('program', '')} · {state(i)} · {deadline(i)}", view)
        node.setCheckState(Qt.CheckState.Unchecked)

    def select_idle():
        for n, info in enumerate(items):
            quiet = info.get('last_output') and time.time() - info['last_output'] >= 5
            candidate = quiet and info.get('shell_only') and info.get('prompt') and not info.get('waiting')
            view.item(n).setCheckState(Qt.CheckState.Checked if candidate else Qt.CheckState.Unchecked)
    idle.clicked.connect(select_idle)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    stop = buttons.addButton(tr('结束选中项', 'Stop selected', 'Arrêter la sélection'),
                             QDialogButtonBox.ButtonRole.DestructiveRole)
    stop.setAutoDefault(False)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
    buttons.rejected.connect(dialog.reject)
    stop.clicked.connect(dialog.accept)
    layout.addWidget(buttons)

    def checked():
        return [i for n, i in enumerate(items) if view.item(n).checkState() == Qt.CheckState.Checked]
    view.itemChanged.connect(lambda: stop.setEnabled(bool(checked())))
    stop.setEnabled(bool(checked()))
    dialog.resize(620, 360)
    accepted = dialog.exec()
    if sip.isdeleted(dialog):
        return []
    result = checked() if accepted else []
    dialog.deleteLater()
    return result


def confirm(parent, text):
    box = QMessageBox(parent)
    box.setWindowTitle(heading())
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    return box.exec() == QMessageBox.StandardButton.Yes


def session_name(info):
    return info.get('tab_name') or info.get('title', '?')


def label(info):
    return session_name(info) + '  #' + info['id'][:6]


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
                    return term
    if detached(info):
        win._add_new_tab(tab_name=info.get('tab_name') or info['title'], tab_cwd=info.get('current_cwd') or info['cwd'])
        if info.get('tab_name'):
            win.tab_widget.currentWidget()._custom_tab_name = info['tab_name']
        attach(win.terminal, info)
        return win.terminal


def attach_group(win, rows, skipped=0):
    targets = {row['id']: locate(win, row) for row in rows}
    until = time.monotonic() + 20

    def complete():
        if sip.isdeleted(win) or getattr(win, '_closing_in_progress', False):
            return
        failed = set()
        for sid, term in targets.items():
            if term is not None and not sip.isdeleted(term):
                if term.is_starting() and time.monotonic() < until:
                    QTimer.singleShot(150, complete)
                    return
                if term.is_running() and getattr(term._backend, 'sid', None) == sid:
                    continue
            failed.add(sid)
        errors = ['#' + sid[:6] + ' · ' + tr('未接管', 'Not attached', 'Non repris') for sid in failed]
        batch_result(win, len(rows) - len(failed), errors, skipped, lambda: retry_attach(win, failed))
    QTimer.singleShot(150, complete)


def retry_attach(win, ids):
    def review(rows):
        available = [row for row in rows if detached(row)]
        if available:
            attach_group(win, available, len(ids) - len(available))
        else:
            QMessageBox.information(win, heading(), tr('任务已退出、已被接管或无法连接。', 'Exited, attached or unavailable.',
                                                       'Terminé, repris ou inaccessible.'))
    read_sessions(win, ids, review)


def state(info):
    if info.get('unresponsive'):
        return tr('无响应', 'Unresponsive', 'Sans réponse')
    outcomes = {'unverified': tr('退出未确认', 'Exit unverified', 'Arrêt non confirmé'),
                'idle': tr('空闲回收', 'Idle cleanup', 'Arrêt pour inactivité'),
                'lost': tr('宿主失联', 'Host lost', 'Hôte perdu'),
                'failed': tr('异常退出', 'Failed', 'Échec'),
                'completed': tr('已完成', 'Completed', 'Terminé'),
                'expired': tr('已到期', 'Expired', 'Expiré'),
                'ended': tr('已结束', 'Stopped', 'Arrêté')}
    if info.get('error'):
        return outcomes.get(info.get('outcome'), tr('连接待恢复', 'Unavailable', 'Indisponible'))
    if info.get('ending'):
        return tr('结束中', 'Stopping', 'Arrêt en cours')
    if info.get('waiting'):
        return tr('可能等待输入', 'May need input', 'Saisie possible')
    if info.get('idle_verified'):
        if info.get('auto_idle'):
            return tr('空闲 · 自动回收', 'Idle · cleanup on', 'Inactif · arrêt auto')
        return tr('空闲 Shell', 'Idle shell', 'Shell inactif')
    if info.get('working'):
        return tr('工作中', 'Working', 'En activité')
    if info.get('shell_only'):
        return tr('仅 Shell', 'Shell only', 'Shell seul')
    return tr('运行中', 'Running', 'En cours')


def session_detail(info):
    reasons = {
        'unverified': tr('无法确认所有进程均已退出，请检查系统进程列表。', 'Some processes may remain. Check the system process list.', 'Vérifiez les processus restants.'),
        'lost': tr('宿主失联，无法确认进程状态。', 'Host lost. Process state unknown.', 'Hôte perdu. État inconnu.'),
        'expired': tr('已达到设定的保活期限。', 'Session reached its deadline.', 'Échéance atteinte.'),
        'failed': tr('程序异常退出，请检查程序日志。', 'Program exited unsuccessfully. Check its logs.', 'Échec du programme. Consultez les journaux.'),
    }
    if info.get('error'):
        return reasons.get(info.get('outcome'), state(info) if info.get('outcome') else str(info['error']))
    lines = [label(info), info.get('title') if info.get('tab_name') else '', info.get('current_cwd') or info.get('cwd')]
    if 'features' not in info:
        lines.append(tr('旧版宿主，部分操作不可用。新建保活终端可使用全部功能。',
                        'Older host. Start a new persistent terminal for all features.',
                        'Ancien hôte. Créez un terminal persistant pour toutes les fonctions.'))
    return '\n'.join(filter(None, lines))


def high_usage(info, cpu):
    return cpu >= 80 or info.get('rss', 0) >= 2 * 1024 ** 3


def manager(win, focus_sid=None):
    dialog = QDialog(win)
    dialog.setWindowTitle(heading())
    import app_config
    from PyQt6.QtWidgets import QCheckBox, QInputDialog, QLineEdit
    from PyQt6.QtGui import QColor
    from themes import THEMES, is_light
    theme = win._current_theme_dict() if win else THEMES['石墨灰']
    light = is_light(theme)
    dialog.resize(1120, 440)
    dialog.setObjectName('sessionManager')
    dialog.setStyleSheet("""
        QDialog#sessionManager { background: %(bg_dark)s; }
        #sessionManager QLabel, #sessionManager QCheckBox { color: %(text)s; }
        #sessionManager QPushButton, #sessionManager QComboBox, #sessionManager QLineEdit {
            color: %(text)s; background: %(bg_light)s; border: 1px solid %(border)s;
            border-radius: 6px; padding: 5px 10px; min-height: 20px;
        }
        #sessionManager QPushButton:hover { background: %(bg_hover)s; }
        #sessionManager QPushButton:disabled { color: %(text_dim)s; background: %(bg_medium)s; }
        #sessionManager QPushButton[role="end"]:enabled { color: %(red)s; }
        #sessionManager QPushButton[role="end"]:hover { background: #b92538; color: white; }
        #sessionManager QPushButton[role="primary"]:enabled { background: #0969bd; color: white; }
        #sessionManager QPushButton[role="primary"]:hover { background: #0979da; }
        #sessionManager QPushButton:focus, #sessionManager QLineEdit:focus { border-color: %(accent)s; }
        #sessionManager QTreeWidget { background: %(bg_medium)s; color: %(text)s;
            selection-background-color: #1763a3; selection-color: white; border: 1px solid %(border)s; }
        #sessionManager QTreeWidget::item { padding: 7px 3px; }
        #sessionManager QHeaderView::section { padding: 6px; background: %(bg_light)s;
            color: %(text)s; border: none; border-right: 1px solid %(border)s; }
    """ % dict(theme, red='#aa172b' if light else '#ff939c'))
    layout = QVBoxLayout(dialog)
    filters = QHBoxLayout()
    layout.addLayout(filters)
    search = QLineEdit()
    search.setClearButtonEnabled(True)
    search.setPlaceholderText(tr('搜索终端、程序、项目或状态', 'Search terminal, program, project or state', 'Terminal, programme, projet ou état'))
    history = QCheckBox(tr('显示已结束', 'Show finished', 'Afficher les terminés'))
    settings = QPushButton('⚙')
    settings.setAccessibleName(tr('后台设置', 'Background settings', 'Réglages'))
    settings.setToolTip(settings.accessibleName())
    options = QMenu(settings)
    settings.setMenu(options)
    hover = options.addAction(tr('悬停预览输出', 'Preview output on hover', 'Aperçu au survol'))
    hover.setCheckable(True)
    hover.setChecked(app_config.read_config().get('session_hover_preview', True) is True)

    def toggle_hover(enabled):
        if not app_config.update_config({'session_hover_preview': enabled}):
            QMessageBox.warning(dialog, heading(), tr('保存失败', 'Save failed', 'Échec de sauvegarde'))
    hover.triggered.connect(toggle_hover)
    options.addSeparator()
    limit = options.addAction(tr('托管数量上限…', 'Session limit…', 'Limite de sessions…'))

    def set_limit():
        value, ok = QInputDialog.getInt(dialog, limit.text(),
            tr('含前台托管终端，0 不限制。只影响新建。', 'Includes attached sessions. 0 = unlimited. New sessions only.',
               'Sessions ouvertes incluses. 0 = illimité. Nouvelles sessions uniquement.'),
            host.session_limit(app_config.read_config()), 0, 999)
        if ok and not app_config.update_config({'session_limit': value}):
            QMessageBox.warning(dialog, heading(), tr('保存失败', 'Save failed', 'Échec de sauvegarde'))
    limit.triggered.connect(set_limit)
    quick = QComboBox()
    quick.addItems([tr('全部状态', 'All states', 'Tous les états'),
                    tr('5 分钟内到期', 'Expires in 5 min', 'Expire dans 5 min'),
                    tr('可能等待输入', 'May need input', 'Saisie possible'),
                    tr('高资源占用', 'High usage', 'Charge élevée')])
    memory = options.addAction(tr('内存提醒…', 'Memory alert…', 'Alerte mémoire…'))

    def set_memory():
        value, ok = QInputDialog.getInt(dialog, memory.text(),
            tr('后台总内存上限（MiB），0 关闭提醒。仅提醒，不结束任务。',
               'Total detached memory (MiB). 0 disables alerts. No tasks are stopped.',
               'Mémoire totale détachée (Mio). 0 désactive les alertes. Aucun arrêt.'),
            memory_limit(app_config.read_config()), 0, 1048576)
        if ok and not app_config.update_config({'session_memory_mib': value}):
            QMessageBox.warning(dialog, heading(), tr('保存失败', 'Save failed', 'Échec de sauvegarde'))
    memory.triggered.connect(set_memory)
    grouped = QCheckBox(tr('按项目分组', 'Group by project', 'Par projet'))
    quick.addItems([tr('收藏', 'Favorites', 'Favoris'), tr('空闲 Shell', 'Idle shells', 'Shells inactifs'),
                    tr('无响应', 'Unresponsive', 'Sans réponse')])
    for widget in (search, quick, history, grouped, settings):
        filters.addWidget(widget)

    summary = QLabel()
    dialog.session_result = QLabel()
    totals = QHBoxLayout()
    totals.addWidget(summary)
    totals.addStretch()
    totals.addWidget(dialog.session_result)
    layout.addLayout(totals)

    class Row(QTreeWidgetItem):
        def setText(self, col, text):
            if self.text(col) != text:
                super().setText(col, text)

        def setToolTip(self, col, text):
            if self.toolTip(col) != text:
                super().setToolTip(col, text)

        def setForeground(self, col, color):
            if self.foreground(col).color() != color:
                super().setForeground(col, color)

        def __lt__(self, other):
            col = self.treeWidget().sortColumn()
            if self.favorite != other.favorite:
                return self.favorite == (self.treeWidget().header().sortIndicatorOrder() == Qt.SortOrder.AscendingOrder)
            if col in (1, 2, 3, 4, 5, 9):
                return self.values[col] < other.values[col]
            return self.text(col).casefold() < other.text(col).casefold()

    class SessionTree(QTreeWidget):
        def keyPressEvent(self, event):
            if not event.modifiers() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Delete):
                if not event.isAutoRepeat():
                    if event.key() == Qt.Key.Key_Delete:
                        end.click()
                    else:
                        open_btn.click()
                event.accept()
                return
            super().keyPressEvent(event)

        def viewportEvent(self, event):
            if event.type() == QEvent.Type.ToolTip:
                node = self.itemAt(event.pos())
                row = items.get(node.data(0, Qt.ItemDataRole.UserRole)) if node else None
                if hover.isChecked() and row and detached(row) and row.get('lease'):
                    hover_preview(row, event.globalPos())
                    return True
            return super().viewportEvent(event)

    tree = SessionTree()
    tree.setSelectionMode(tree.SelectionMode.ExtendedSelection)
    tree.setRootIsDecorated(False)
    tree.setHeaderLabels([tr('终端', 'Terminal', 'Terminal'), tr('到期', 'Expires', 'Échéance'), tr('运行', 'Uptime', 'Durée'),
                          'CPU', tr('内存', 'Memory', 'Mémoire'), tr('最后输出', 'Last output', 'Dernière sortie'),
                          tr('状态', 'State', 'État'), tr('程序', 'Program', 'Programme'),
                          tr('项目', 'Project', 'Projet'), tr('子进程', 'Children', 'Enfants')])
    tree.sortByColumn(1, Qt.SortOrder.AscendingOrder)
    header = tree.header()
    for pos, col in enumerate((8, 7, 0, 6, 9, 1, 2, 3, 4, 5)):
        header.moveSection(header.visualIndex(col), pos)
    for col, width in enumerate((156, 96, 78, 66, 99, 108, 136, 89, 144, 82)):
        tree.setColumnWidth(col, width)
    prefs = app_config.read_config().get('session_manager_view')
    if isinstance(prefs, dict):
        grouped.setChecked(prefs.get('grouped') is True)
        size = prefs.get('size')
        if isinstance(size, list) and len(size) == 2 and all(type(v) is int and 300 <= v <= 8192 for v in size):
            dialog.resize(*size)
        widths = prefs.get('widths')
        if isinstance(widths, list) and len(widths) in (9, tree.columnCount()) and widths != [320, 150] + [100] * 7:
            for col, width in enumerate(widths):
                if type(width) is int and 40 <= width <= 4096:
                    tree.setColumnWidth(col, width)
        col = prefs.get('column')
        if type(col) is int and 0 <= col < tree.columnCount():
            tree.sortByColumn(col, Qt.SortOrder.DescendingOrder if prefs.get('desc') else Qt.SortOrder.AscendingOrder)
    layout.addWidget(tree, 1)
    empty = QLabel()
    empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
    empty.hide()
    layout.addWidget(empty, 1)
    pending = set()
    controls = QHBoxLayout()
    layout.addLayout(controls)
    items = {}
    # None indicates a complete snapshot. Keep old rows visible during a
    # slow scan, but never silently reduce a selection to a subset of rows.
    received = None
    scan_failed = False
    groups = {}
    last = {}
    hover_busy = False

    def hover_preview(row, pos):
        nonlocal hover_busy
        from html import escape
        from PyQt6.QtGui import QCursor
        from PyQt6.QtWidgets import QToolTip
        if hover_busy or (received is not None and row['id'] not in received):
            return
        hover_busy = True
        sid, lease = row['id'], row['lease']
        lines = []

        def load():
            try:
                output = host.request(sid, 'preview', lease=lease)['lines']
                lines.extend([line.rstrip()[:120] for line in output if line.strip()][-5:])
            except host.ERRORS:
                pass

        def display():
            nonlocal hover_busy
            if sip.isdeleted(dialog) or not dialog.isVisible():
                return
            if worker.is_alive():
                QTimer.singleShot(50, display)
                return
            hover_busy = False
            current = items.get(sid)
            node = tree.itemAt(tree.viewport().mapFromGlobal(QCursor.pos()))
            if (hover.isChecked() and current and detached(current) and current.get('lease') == lease
                    and current['node'] is node and dialog.isActiveWindow()):
                body = session_detail(current) + '\n\n' + '\n'.join(lines)
                QToolTip.showText(pos, '<pre>' + escape(body.rstrip()) + '</pre>', tree.viewport(),
                                  tree.visualItemRect(node), 6000)

        worker = threading.Thread(target=load, daemon=True)
        worker.start()
        QTimer.singleShot(50, display)

    def visible():
        if received is not None:
            return []
        return [i for i in items.values() if detached(i) and not i['node'].isHidden()
                and (not i['node'].parent() or i['node'].parent().isExpanded())]

    def selected():
        rows = [items[n.data(0, Qt.ItemDataRole.UserRole)] for n in tree.selectedItems()
                if not n.isHidden() and n.data(0, Qt.ItemDataRole.UserRole) in items]
        if received is not None and (len(rows) != 1 or rows[0]['id'] not in received):
            return []
        return rows

    def action(text, fn, multi=False):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(lambda: fn(selected() if multi else selected()[0]) if selected() else None)
        controls.addWidget(button)
        return button

    def take(rows):
        dialog.accept()
        attach_group(win, rows)

    def preview(info):
        if info.get('saved_screen'):
            try:
                lines = host.read_local(info['id'], '.screen')
                if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
                    raise ValueError()
            except host.ERRORS:
                QMessageBox.warning(dialog, heading(), tr('画面已失效', 'Screen unavailable', 'Écran indisponible'))
                return
            show_output(info, lines)
            return
        run_requests(dialog, [(info['id'], 'preview', dict(lease=info.get('lease')))],
                     lambda result: show_output(info, result['lines']))

    def show_output(info, lines):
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
        if not sip.isdeleted(box):
            box.deleteLater()

    open_btn = action(tr('接管 / 定位', 'Attach / Locate', 'Reprendre / Localiser'), take, True)
    preview_btn = action(tr('预览', 'Preview', 'Aperçu'), preview)
    extend = QPushButton(tr('续时', 'Extend', 'Prolonger'))
    controls.addWidget(extend)
    durations_menu = QMenu(extend)
    extend.setMenu(durations_menu)
    plus = durations_menu.addAction('+2 h')
    change = durations_menu.addAction(tr('修改期限…', 'Duration…', 'Durée…'))
    more = QPushButton(tr('更多', 'More', 'Plus'))
    controls.addWidget(more)
    actions = QMenu(more)
    more.setMenu(actions)
    rename = actions.addAction(tr('重命名…', 'Rename…', 'Renommer…'))
    favorite = actions.addAction(tr('收藏', 'Favorite', 'Favori'))
    favorite.setCheckable(True)
    auto_idle = actions.addAction(tr('空闲一小时自动回收', 'Stop after one idle hour', 'Arrêt après une heure d’inactivité'))
    auto_idle.setCheckable(True)
    capture = actions.addAction(tr('异常退出时保留画面…', 'Keep screen on failure…', 'Conserver l’écran en cas d’échec…'))
    capture.setCheckable(True)
    recheck = actions.addAction(tr('重新检查残留进程…', 'Check remaining processes…', 'Vérifier les processus…'))
    erase = actions.addAction(tr('删除保存的画面', 'Delete saved screen', 'Supprimer la capture'))
    actions.addSeparator()
    new_window = actions.addAction(tr('在新窗口接管', 'Attach in new window', 'Reprendre dans une nouvelle fenêtre'))
    project = actions.addAction(tr('打开项目目录', 'Open project folder', 'Ouvrir le dossier du projet'))
    copy_cwd = actions.addAction(tr('复制工作目录', 'Copy working directory', 'Copier le dossier courant'))
    copy_pid = actions.addAction(tr('复制进程 ID', 'Copy process ID', 'Copier le PID'))
    actions.addSeparator()

    def set_option(row, op, **kwargs):
        run_requests(dialog, [(row['id'], op, dict(lease=row['lease'], **kwargs))],
                     lambda _: dialog._refresh_sessions() if dialog._refresh_sessions else None)

    def rename_row(row):
        name, ok = QInputDialog.getText(dialog, rename.text(), tr('终端名称', 'Terminal name', 'Nom du terminal'),
                                        text=row.get('tab_name') or row.get('title', ''))
        if ok:
            set_option(row, 'rename', name=name.strip())

    def toggle_idle(row):
        if row.get('auto_idle') or confirm(dialog, label(row) + '\n' + tr(
                '仅本次后台有效。持续空闲一小时后结束，有活动或接管即取消。',
                'Stop after one idle hour? Activity or reattaching cancels this setting.',
                'Arrêt après une heure inactive ? Toute activité ou reprise annule ce réglage.')):
            set_option(row, 'auto_idle', enabled=not row.get('auto_idle'))

    def toggle_capture(row):
        enabled = not row['capture']
        if enabled and not confirm(dialog, label(row) + '\n' + tr(
                '仅本次后台有效。每 5 秒将可见画面（最多 100 行，可能含敏感内容）以明文保存在本机。接管、关闭此功能或正常结束时删除。异常退出后仅能查看保存未满 24 小时的画面。',
                'Save up to 100 visible lines locally as plain text every 5 seconds? May contain secrets. Deleted on attach, disable or normal exit. After failure, only snapshots under 24 h old can be viewed.',
                'Enregistrer localement en clair jusqu’à 100 lignes toutes les 5 s ? Données potentiellement sensibles. Suppression à la reprise, à la désactivation ou à la fin normale. Après un échec, seules les captures de moins de 24 h sont accessibles.')):
            return
        set_option(row, 'capture', enabled=enabled)

    def remove_screen(row):
        try:
            host.discard_checkpoint(host.credential(row['id']).with_suffix('.screen'))
        except OSError as exc:
            QMessageBox.warning(dialog, heading(), str(exc))
        finally:
            dialog._refresh_sessions()

    def check_processes(row):
        try:
            processes, unknown = host.check_remaining(row['id'])
        except (TypeError, KeyError, *host.ERRORS):
            processes, unknown = [], True
        lines = [f'{pid} · {name}' for pid, name in processes]
        if unknown:
            lines.append(tr('无法核实完整进程树，请检查系统进程列表。', 'Check the system process list. Some identities could not be verified.',
                            'Vérifiez la liste des processus du système.'))
        elif not lines:
            lines.append(tr('已记录的进程均已退出。', 'All recorded processes have exited.', 'Tous les processus enregistrés sont arrêtés.'))
        show_output(row, lines)

    def attach_new(row):
        window = win._open_new_window(empty=True)
        if window is None:
            QMessageBox.warning(dialog, heading(), tr('无法打开窗口', 'Cannot open window', 'Ouverture impossible'))
            return
        dialog.accept()
        quick_attach(window, [row])

    def open_project(row):
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        path = row['cwd']
        if not os.path.isdir(path) or not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            QMessageBox.warning(dialog, heading(), tr('无法打开项目目录', 'Cannot open project folder', 'Dossier inaccessible'))

    def change_duration(i):
        renew(dialog, i['id'], i['ttl'], lease=i.get('lease'), expected=i['deadline'])

    def stop(rows):
        if len(rows) == 1 and rows[0].get('can_force'):
            row = rows[0]
            if confirm(dialog, tr('立即强制结束？未保存的数据将丢失。', 'Force stop now? Unsaved work will be lost.',
                                  'Forcer l’arrêt ? Les données non enregistrées seront perdues.') + '\n' + label(row)):
                run_requests(dialog, [(row['id'], 'force', dict(lease=row['lease']))])
        else:
            end_sessions(dialog, rows)
    controls.addStretch()
    end_text = tr('结束', 'End', 'Arrêter')
    end = action(end_text, stop, True)
    end.setProperty('role', 'end')
    open_btn.setProperty('role', 'primary')
    take_all = actions.addAction(tr('全部接管', 'Attach all', 'Tout reprendre'))
    plus_all = actions.addAction(tr('全部续时 +2 h', 'Extend all +2 h', 'Prolonger tous +2 h'))
    all_btn = actions.addAction(tr('结束全部后台终端…', 'End all detached…', 'Arrêter tous les terminaux détachés…'))
    from app_updater import bundle_path
    bundle = bundle_path()
    if bundle:
        from session_update import backup_candidates, manage_backups
        if backup_candidates(bundle):
            options.addAction(tr('旧版副本…', 'Previous versions…', 'Versions précédentes…'),
                              lambda: manage_backups(dialog, bundle))

    # Freeze both the selection and the filtered batch when opening a menu.
    picked_targets, batch_targets = [], []

    def prepare_actions():
        picked_targets[:] = selected()
        batch_targets[:] = visible()
        enable()

    actions.aboutToShow.connect(prepare_actions)
    durations_menu.aboutToShow.connect(prepare_actions)
    take_all.triggered.connect(lambda: take(list(batch_targets)))
    plus_all.triggered.connect(lambda: extend_many(dialog, batch_targets))
    all_btn.triggered.connect(lambda: end_sessions(dialog, list(batch_targets), review=True))
    plus.triggered.connect(lambda: extend_many(dialog, picked_targets))
    change.triggered.connect(lambda: change_duration(picked_targets[0]))
    rename.triggered.connect(lambda: rename_row(picked_targets[0]))
    favorite.triggered.connect(lambda checked: set_option(picked_targets[0], 'favorite', enabled=checked))
    auto_idle.triggered.connect(lambda: toggle_idle(picked_targets[0]))
    capture.triggered.connect(lambda: toggle_capture(picked_targets[0]))
    recheck.triggered.connect(lambda: check_processes(picked_targets[0]))
    erase.triggered.connect(lambda: remove_screen(picked_targets[0]))
    new_window.triggered.connect(lambda: attach_new(picked_targets[0]))
    project.triggered.connect(lambda: open_project(picked_targets[0]))
    copy_cwd.triggered.connect(lambda: QApplication.clipboard().setText(
        picked_targets[0].get('current_cwd') or picked_targets[0]['cwd']))
    copy_pid.triggered.connect(lambda: QApplication.clipboard().setText(str(picked_targets[0]['pid'])))
    options.addSeparator()
    cleanup = options.addAction('')
    idle_targets = []

    def prepare_cleanup():
        # Keep the targets stable while the menu is open, even across refreshes.
        idle_targets[:] = [i for i in visible() if i.get('idle_verified')]
        cleanup.setText(tr('结束空闲 Shell', 'End idle shells', 'Arrêter les shells inactifs') + f' ({len(idle_targets)})')
        cleanup.setEnabled(bool(idle_targets))

    options.aboutToShow.connect(prepare_cleanup)
    cleanup.triggered.connect(lambda: end_sessions(dialog, idle_targets, idle_only=True))

    def update_summary():
        if received is not None:
            summary.setText(tr('刷新失败，正在重试…', 'Refresh failed, retrying…', 'Échec, nouvelle tentative…')
                            if scan_failed else tr('正在刷新，已返回 {} 项…', 'Refreshing, {} received…',
                                                   'Actualisation, {} reçus…').format(len(received)))
            return
        background = [i for i in items.values() if detached(i)]
        cpu = [i['node'].values[3] for i in background if i['node'].values[3] >= 0]
        ram = [i['rss'] for i in background if 'rss' in i]
        cpu_text = f'{sum(cpu):.1f}%' if len(cpu) == len(background) else '—'
        ram_text = f'{sum(ram) / 1048576:.1f} MiB' if len(ram) == len(background) else '—'
        stopping = sum(bool(i.get('ending')) for i in items.values())
        counts = f'{heading()} {len(background)}'
        legacy = sum('features' not in i for i in background)
        if legacy:
            counts += '  ·  ' + tr('旧版宿主', 'Older hosts', 'Anciens hôtes') + f' {legacy}'
        if stopping:
            counts += '  ·  ' + tr('结束中', 'Stopping', 'Arrêt en cours') + f' {stopping}'
        summary.setText(counts + (f'  ·  CPU {cpu_text}  ·  {ram_text}' if background else ''))

    def mark_stopping(jobs, active):
        for sid, _, args in jobs:
            key = sid, args['lease']
            if not active:
                pending.discard(key)
                continue
            pending.add(key)
            i = items.get(sid)
            if i and i.get('lease') == args['lease']:
                i.update(ending=True, can_force=False)
                i['node'].setText(6, state(i))
                i['node'].setText(1, '—')
                i['node'].setForeground(6, QColor('#905200' if light else '#ffbf66'))
        update_summary()
        enable()
    dialog.mark_stopping = mark_stopping

    def enable():
        picked = selected()
        valid = len(picked) == 1 and not picked[0].get('error') and not picked[0].get('ending')
        open_btn.setEnabled(valid or (bool(picked) and all(map(detached, picked))))
        single = picked[0] if len(picked) == 1 else {}
        preview_btn.setEnabled(valid or bool(single.get('saved_screen')))
        preview_btn.setToolTip(tr('只读查看上次保存的画面', 'View saved screen (read only)', 'Voir la capture en lecture seule')
                               if single.get('saved_screen') else '')
        force = len(picked) == 1 and bool(picked[0].get('can_force'))
        end.setText(tr('强制结束…', 'Force stop…', 'Forcer l’arrêt…') if force else end_text)
        stoppable = bool(picked) and all(map(detached, picked))
        end.setEnabled(force or stoppable)
        extend.setEnabled(valid or (stoppable and any(i['deadline'] for i in picked)))
        if received is not None:
            for action in (all_btn, take_all, plus_all, cleanup):
                action.setEnabled(False)
            if len(picked_targets) > 1:
                plus.setEnabled(False)
        if actions.isVisible() or durations_menu.isVisible():
            return
        change.setEnabled(valid)
        plus.setEnabled(stoppable and any(i['deadline'] for i in picked))
        editable = valid and stoppable and 'favorite' in picked[0]
        capture.setEnabled(editable and 'capture' in single)
        capture.setChecked(bool(single.get('capture')))
        recheck.setVisible(single.get('outcome') == 'unverified')
        erase.setVisible(bool(single.get('saved_screen')))
        new_window.setEnabled(bool(win and valid and stoppable))
        project.setEnabled(valid and bool(single.get('cwd')))
        copy_cwd.setEnabled(valid and bool(single.get('current_cwd') or single.get('cwd')))
        copy_pid.setEnabled(valid and bool(single.get('pid')))
        rename.setEnabled(editable)
        favorite.setEnabled(editable)
        favorite.setChecked(bool(editable and picked[0].get('favorite')))
        auto_idle.setEnabled(bool(editable and (picked[0].get('idle_verified') or picked[0].get('auto_idle'))))
        auto_idle.setChecked(bool(editable and picked[0].get('auto_idle')))
        all_btn.setEnabled(bool(visible()))
        take_all.setEnabled(all_btn.isEnabled())
        plus_all.setEnabled(any(i['deadline'] for i in visible()))

    def context_menu(point):
        node = tree.itemAt(point)
        if not node or node.data(0, Qt.ItemDataRole.UserRole) not in items:
            return
        tree.clearSelection()
        tree.setCurrentItem(node)
        node.setSelected(True)
        if not selected():
            return
        row = items[node.data(0, Qt.ItemDataRole.UserRole)]
        menu = QMenu(tree)
        for button, fn in ((open_btn, lambda: take([row])), (preview_btn, lambda: preview(row)),
                           (plus, lambda: extend_many(dialog, [row])), (change, lambda: change_duration(row)),
                           (end, lambda: stop([row]))):
            menu.addAction(button.text(), fn).setEnabled(button.isEnabled())
        if new_window.isEnabled():
            menu.addAction(new_window.text(), lambda: attach_new(row))
        if project.isEnabled():
            menu.addAction(project.text(), lambda: open_project(row))
        if row.get('outcome') == 'unverified':
            menu.addAction(recheck.text(), lambda: check_processes(row))
        if detached(row) and 'favorite' in row:
            menu.addAction(rename.text(), lambda: rename_row(row))
            star = menu.addAction(favorite.text(), lambda: set_option(row, 'favorite', enabled=not row['favorite']))
            star.setCheckable(True)
            star.setChecked(row['favorite'])
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(tree.viewport().mapToGlobal(point))

    tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    tree.customContextMenuRequested.connect(context_menu)

    def apply_filter():
        query = search.text().strip().casefold()
        for i in items.values():
            node = i['node']
            text = ' '.join([node.text(c) for c in (0, 6, 7, 8)] + [i.get('cwd', ''), i.get('title', ''), i['id']])
            hidden = bool(i.get('outcome') and i['outcome'] != 'unverified' and not history.isChecked()) or query not in text.casefold()
            mode = quick.currentIndex()
            if mode == 1:
                hidden |= not (detached(i) and bool(effective_deadline(i)) and effective_deadline(i) <= time.time() + 300)
            elif mode == 2:
                hidden |= not i.get('waiting', False)
            elif mode == 3:
                hidden |= not high_usage(i, node.values[3])
            elif mode == 4:
                hidden |= not i.get('favorite')
            elif mode == 5:
                hidden |= not i.get('idle_verified')
            elif mode == 6:
                hidden |= not i.get('unresponsive')
            if hidden:
                node.setSelected(False)
            node.setHidden(hidden)
        for group in groups.values():
            group.setHidden(all(group.child(k).isHidden() for k in range(group.childCount())))
        show = any(not i['node'].isHidden() for i in items.values())
        tree.setVisible(show)
        empty.setVisible(not show)
        empty.setText(tr('没有匹配的终端', 'No matching terminals', 'Aucun résultat') if query or quick.currentIndex()
                      else tr('暂无后台终端', 'No background terminals', 'Aucun terminal en arrière-plan'))
        enable()

    search.textChanged.connect(apply_filter)
    history.toggled.connect(apply_filter)
    quick.currentIndexChanged.connect(apply_filter)

    def project_parent(i):
        folder = i.get('cwd', '')
        parent = tree.invisibleRootItem()
        if grouped.isChecked():
            if folder not in groups:
                group = groups[folder] = QTreeWidgetItem(tree)
                group.setFlags(Qt.ItemFlag.ItemIsEnabled)
                group.setText(8, os.path.basename(folder) or folder or '—')
                group.setText(0, folder)
                group.setToolTip(8, folder)
                group.setExpanded(True)
            parent = groups[folder]
        return parent

    def prune_groups():
        for folder, group in list(groups.items()):
            if not group.childCount():
                tree.takeTopLevelItem(tree.indexOfTopLevelItem(group))
                del groups[folder]

    def incomplete(failed=False):
        nonlocal received, scan_failed
        received = set()
        scan_failed = failed
        update_summary()
        enable()

    def refresh(rows, *, partial=False):
        nonlocal focus_sid, received, scan_failed
        if partial:
            if received is None or scan_failed:
                incomplete()
            received.update(row['id'] for row in rows)
        else:
            received = None
            scan_failed = False
            publish = getattr(QApplication.instance(), '_publish_session_summary', None)
            if win and publish:
                publish([{k: v for k, v in i.items() if k != 'node'} for i in rows if not i.get('outcome')])
        now = time.time()
        tree.setSortingEnabled(False)
        nodes = {sid: i['node'] for sid, i in items.items()}
        tree.setRootIsDecorated(grouped.isChecked())
        if not partial:
            items.clear()
        live = {i['id'] for i in rows}
        for i in sorted(rows, key=lambda x: effective_deadline(x) or float('inf')):
            sid = i['id']
            if (sid, i.get('lease')) in pending:
                i.update(ending=True, can_force=False)
            items[sid] = i
            node = nodes.pop(sid, None)
            # The final scan includes the same dictionaries already delivered
            # incrementally. Don't sample CPU twice or repaint unchanged rows.
            if node is not None and i.get('node') is node:
                continue
            parent = project_parent(i)
            if node is not None and (node.parent() or tree.invisibleRootItem()) is not parent:
                old_parent = node.parent() or tree.invisibleRootItem()
                old_parent.removeChild(node)
                parent.addChild(node)
            if node is None:
                node = Row(parent)
                node.setData(0, Qt.ItemDataRole.UserRole, sid)
            i['node'] = node
            node.favorite = bool(i.get('favorite'))
            node.values = {1: effective_deadline(i) or float('inf'), 2: now - i.get('started', now),
                           3: -1, 4: i.get('rss', -1), 5: i.get('last_output') or 0,
                           9: len(i['jobs']) - 1 if i.get('jobs') else -1}
            node.setText(9, str(node.values[9]) if node.values[9] >= 0 else '—')
            node.setText(7, i.get('program', ''))
            node.setText(8, os.path.basename(i.get('cwd', '')))
            node.setText(6, state(i))
            title = i.get('tab_name') or i.get('title')
            name = title if title and not i.get('outcome') else '#' + sid[:6]
            node.setText(0, ('★ ' if i.get('favorite') else '') + name)
            detail = session_detail(i)
            for col in (0, 6, 7, 8):
                node.setToolTip(col, detail)
            color = theme['text']
            if i.get('ending') or i.get('waiting'):
                color = '#905200' if light else '#ffbf66'
            elif i.get('error'):
                color = theme['text_dim'] if i.get('outcome') in ('ended', 'completed') else ('#ac2133' if light else '#ff939c')
            elif detached(i):
                color = '#08704b' if light else '#58d9ac'
            node.setForeground(6, QColor(color))
            if i.get('error'):
                for col in range(1, 6):
                    node.setText(col, '')
                if i.get('stamp'):
                    node.setText(1, time.strftime('%m-%d %H:%M', time.localtime(i['stamp'])))
                continue
            due = effective_deadline(i)
            remaining = max(0, int((due - now + 59) // 60)) if due and not i.get('ending') else 0
            expires = f'{remaining // 60}h {remaining % 60}m' if remaining else deadline(i)
            if i.get('auto_idle') and not i.get('idle_deadline'):
                expires = tr('回收时间未知', 'Unknown', 'Inconnu')
            node.setText(1, '—' if i.get('ending') else expires)
            node.setToolTip(1, deadline(i))
            cpu_text = ram_text = ''
            if i.get('last_output'):
                node.setText(5, time.strftime('%H:%M:%S', time.localtime(i['last_output'])))
            mins = int((now - i['started']) / 60)
            node.setText(2, f'{mins // 60}h {mins % 60}m')
            if sid in last and 'cpu_time' in i:
                ts, cpu = last[sid]
                node.values[3] = max(0, i['cpu_time'] - cpu) * 100 / max(.01, now - ts)
                cpu_text = f'{node.values[3]:.1f}%'
            if 'rss' in i and 'cpu_time' in i:
                last[sid] = now, i['cpu_time']
                ram_text = f"{i['rss']/1048576:.1f} MiB"
            node.setText(3, cpu_text)
            node.setText(4, ram_text)
            for col, high in ((3, node.values[3] >= 80), (4, node.values[4] >= 2 * 1024 ** 3)):
                node.setForeground(col, QColor(('#aa172b' if light else '#ff939c') if high else theme['text']))
        if not partial:
            for sid in last.keys() - live:
                del last[sid]
            for node in nodes.values():
                (node.parent() or tree.invisibleRootItem()).removeChild(node)
            prune_groups()
        update_summary()
        tree.setSortingEnabled(True)
        apply_filter()
        if focus_sid in items:
            history.setChecked(True)
            if items[focus_sid]['node'].parent():
                items[focus_sid]['node'].parent().setExpanded(True)
            tree.setCurrentItem(items[focus_sid]['node'])
            tree.scrollToItem(items[focus_sid]['node'])
            focus_sid = None
    tree.itemSelectionChanged.connect(enable)
    tree.itemDoubleClicked.connect(lambda node, _: open_btn.click() if isinstance(node, Row) else None)
    tree.itemExpanded.connect(enable)
    def collapsed(group):
        for n in range(group.childCount()):
            group.child(n).setSelected(False)
        enable()
    tree.itemCollapsed.connect(collapsed)
    def regroup():
        # Reparent without changing resource sampling baselines or live settings.
        tree.setSortingEnabled(False)
        for row in items.values():
            node = row['node']
            old_parent = node.parent() or tree.invisibleRootItem()
            old_parent.removeChild(node)
            project_parent(row).addChild(node)
        prune_groups()
        tree.setRootIsDecorated(grouped.isChecked())
        tree.setSortingEnabled(True)
        apply_filter()
    grouped.toggled.connect(regroup)
    for button in dialog.findChildren(QPushButton):
        button.setAutoDefault(False)
    enable()
    dialog._incomplete_sessions = incomplete
    dialog._partial_sessions = lambda rows: refresh(rows, partial=True)
    app = QApplication.instance()
    dialog._refresh_sessions = poll(dialog, 'metrics', refresh, 2000, history=True)
    app._manager_sampling = True
    try:
        dialog.exec()
    finally:
        app._manager_sampling = False
        trigger = getattr(app, '_refresh_sessions', None)
        if win and not sip.isdeleted(win) and trigger:
            trigger()
    if sip.isdeleted(dialog):
        return
    view = dict(grouped=grouped.isChecked(), size=[dialog.width(), dialog.height()],
                widths=[tree.columnWidth(c) for c in range(tree.columnCount())],
                column=tree.header().sortIndicatorSection(),
                desc=tree.header().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder)
    if view != prefs:
        app_config.update_config({'session_manager_view': view})
    dialog.deleteLater()


def detached(item):
    return not (item.get('error') or item.get('attached') or item.get('ending'))


def extend_session(parent, item):
    extend_many(parent, [item])


def extend_many(parent, items):
    jobs = [(i['id'], 'renew', dict(ttl=7200, extend=True, lease=i.get('lease'),
                                   expected=i['deadline'])) for i in items if i['deadline']]
    run_requests(parent, jobs, skipped=len(items) - len(jobs))


def _collect_sessions(op, history, updates, result):
    try:
        rows = list(host.sessions(op, progress=updates.append) if updates is not None else host.sessions(op))
        if history:
            live = {i['id'] for i in rows}
            rows.extend(i for i in host.recent_exits() if i['id'] not in live)
    except Exception:
        # Always release pending. A failed scan must not look like an empty list.
        import logging
        logging.getLogger(__name__).warning('Session scan failed, retrying', exc_info=True)
        rows = None
    result.append(rows)


class _SessionPoll(QTimer):
    """Keep the timeout receiver and timer on the same Qt lifetime."""

    def __init__(self, parent, op, callback, interval, history, active, wall_clock):
        from collections import deque
        super().__init__(parent)
        self.op = op
        self.callback = callback
        self.history = history
        self.interval_ms = interval
        self.active_check = active
        self.wall_clock = wall_clock
        self.partial = getattr(parent, '_partial_sessions', None)
        self.incomplete = getattr(parent, '_incomplete_sessions', None)
        self.updates = deque() if self.partial else None
        self.result = []
        self.closed = self.pending = self.requested = self.slow = False
        self.next_scan = 0
        self.last_tick = wall_clock()
        if isinstance(parent, QDialog):
            parent.finished.connect(self.shutdown)
        self.timeout.connect(self.tick)
        self.start(50)

    @pyqtSlot()
    def shutdown(self):
        self.closed = True
        self.stop()

    def refresh(self):
        if sip.isdeleted(self) or self.closed:
            return
        self.next_scan = 0
        # Don't start overlapping scans or publish a pre-stop snapshot.
        self.requested = self.pending
        if not self.pending:
            self.start(1)

    @pyqtSlot()
    def tick(self):
        if sip.isdeleted(self) or self.closed:
            return
        parent = self.parent()
        now = self.wall_clock()
        # A gap in wall time also detects wake on systems that pause monotonic time.
        resumed = now < self.last_tick or now - self.last_tick > 3
        self.last_tick = now
        if resumed:
            self.next_scan = 0
            self.requested = self.pending
        if not self.pending and now < self.next_scan:
            self.setInterval(max(1, min(1000, int((self.next_scan - now) * 1000))))
            return
        # Fast polls replace the previous complete snapshot in a single tick.
        if self.pending and not self.result and not self.slow and self.incomplete:
            self.slow = True
            self.incomplete()
        if self.pending and not self.result and self.updates and not self.requested:
            self.partial([self.updates.popleft() for _ in range(len(self.updates))])
        if self.result:
            if self.updates is not None:
                self.updates.clear()
            self.pending = False
            rows = self.result.pop()
            if rows is None:
                if self.incomplete:
                    self.incomplete(failed=True)
                self.setInterval(1000)
                self.requested = False
                return
            if not self.requested:
                stopping = isinstance(parent, QDialog) and any(row.get('ending') for row in rows)
                if stopping:
                    self.setInterval(250)
                elif not rows and not isinstance(parent, QDialog):
                    self.next_scan = now + max(self.interval_ms, 10000) / 1000
                    self.setInterval(1000)
                else:
                    self.next_scan = now + self.interval_ms / 1000
                    self.setInterval(min(self.interval_ms, 1000))
                self.callback(rows)
                return
            self.requested = False
        if not self.pending:
            if self.active_check is not None and not self.active_check():
                self.setInterval(self.interval_ms)
                return
            if isinstance(parent, QDialog) and (parent.isMinimized() or not parent.isVisible()):
                self.setInterval(500)
                return
            self.pending = True
            self.slow = False
            self.setInterval(100)
            threading.Thread(target=_collect_sessions, daemon=True,
                             args=(self.op, self.history, self.updates, self.result)).start()


def poll(parent, op, callback, interval, *, history=False, active=None, wall_clock=time.time):
    return _SessionPoll(parent, op, callback, interval, history, active, wall_clock).refresh


def memory_limit(config):
    value = config.get('session_memory_mib')
    return value if type(value) is int and 0 <= value <= 1048576 else 0


class ResourceAlerts:
    def __init__(self):
        self.samples = {}
        self.notified = set()
        self.reminded = {}
        self.idle_notified = set()
        self.waiting = {}
        self.over_limit = False

    def memory_crossed(self, rows, limit):
        total = sum(i.get('rss', 0) for i in rows)
        over = bool(limit and total >= limit * 1048576)
        notify = over and not self.over_limit
        if over or not limit or all('rss' in i for i in rows):
            self.over_limit = over
        return notify

    def waiting_too_long(self, rows, now):
        current = {}
        due = []
        for row in rows:
            if not row.get('waiting'):
                continue
            key = row['id'], row.get('lease')
            start, last, sent = self.waiting.get(key, (now, now, False))
            if now - last > 30:
                start, sent = now, False
            if not sent and now - start >= 900:
                due.append(row)
                sent = True
            current[key] = start, now, sent
        self.waiting = current
        return due

    def idle_shells(self, rows, now):
        current = {(i['id'], i.get('lease')) for i in rows}
        self.idle_notified.intersection_update(current)
        due = []
        for i in rows:
            key = i['id'], i.get('lease')
            if (i.get('idle_verified') and i.get('notifications', True) and key not in self.idle_notified
                    and i.get('detached_at') and i.get('last_output')
                    and i.get('idle_seconds', now - max(i['detached_at'], i['last_output'])) >= host.IDLE_TIMEOUT):
                self.idle_notified.add(key)
                due.append(i)
        return due

    def forgotten(self, rows, now):
        periods = {i['lease']: int((now - i['detached_at']) // 86400) for i in rows
                   if i.get('lease') and i.get('detached_at')}
        due = [i for i in rows if periods.get(i.get('lease'), 0) > self.reminded.get(i.get('lease'), 0)]
        self.reminded = periods
        return due

    def check(self, rows, now):
        busy = set()
        if len(rows) >= 8:
            busy.add('count')
        samples = {}
        for row in rows:
            sid = row['id']
            if 'cpu_time' not in row:
                continue
            cpu = row['cpu_time']
            last, before, since = self.samples.get(sid, (now, cpu, None))
            high = high_usage(row, 100 * (cpu - before) / (now - last) if now > last else 0)
            if not high or now - last > 20:
                since = None
            elif since is None:
                since = now
            elif now - since >= 60:
                busy.add(sid)
            samples[sid] = now, cpu, since
        self.samples = samples
        new = busy - self.notified
        self.notified = busy
        return new


class ExpiryContext(NamedTuple):
    lease: str
    deadline: float
    title: str
    idle_revision: int | None = None

    def policy_key(self):
        # The wall-clock projection of the same idle policy can shift on wake.
        return (self.lease, self.idle_revision, self.deadline if self.idle_revision is None else None)


class TaskContext(NamedTuple):
    lease: str | None
    waiting: bool
    working: bool
    detached_at: float | None


class TaskAlerts:
    def __init__(self):
        self.previous = {}

    def events(self, rows):
        current = {}
        for row in rows:
            sid = row['id']
            if row.get('outcome'):
                marker = host.credential(sid).with_suffix('.notice')
                try:
                    marker.unlink()
                except OSError:
                    continue
                if time.time() - row['stamp'] < 300:
                    yield sid, state(row)
                continue
            if not detached(row) or not row.get('notifications'):
                continue
            key = sid, row.get('lease')
            old = self.previous.get(key, {})
            current[key] = row
            if row.get('waiting') and not old.get('waiting'):
                yield sid, state(row)
            elif (old.get('working') and row.get('worked') and not row.get('working')
                  or old.get('jobs') and not old.get('shell_only') and row.get('prompt')):
                yield sid, tr('任务已返回提示符', 'Task returned to prompt', 'Retour à l’invite')
        self.previous = current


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
    alerts = ResourceAlerts()
    tasks = TaskAlerts()
    queued = []
    target = ''
    target_context = None
    until = 0

    def notify(title, text, sid='', context=None):
        if icon.supportsMessages():
            queued.append((title, text, sid, context))

    def deliver():
        nonlocal target, target_context, until
        if queued and time.monotonic() >= until:
            title, text, target, target_context = queued.pop(0)
            until = time.monotonic() + 10
            icon.show()
            icon.showMessage(title, text)

    def reopen(sid='', detached_at=None):
        # Pass a timestamp, never the lease secret, through argv and GUI forwarding.
        if sid and detached_at is not None:
            sid = f'{sid}@{detached_at}'
        try:
            host.spawn(host.original_app() + ['--sessions-open', sid])
        except OSError as exc:
            QMessageBox.warning(None, heading(), str(exc))

    def update(rows):
        nonlocal target
        if menu.isVisible() or app.activeModalWidget():
            return
        background = [i for i in rows if detached(i)]
        # Drop stale prompts after a mute, attach or exit. The tray click
        # signal carries no message ID, so display one notification at a time.
        contexts = {i['id']: TaskContext(i.get('lease'), bool(i.get('waiting')),
                                         bool(i.get('working')), i.get('detached_at'))
                    for i in background if i.get('notifications')}
        contexts.update((i['id'], i['outcome']) for i in rows if i.get('outcome'))
        expiry = {}
        for row in background:
            due = effective_deadline(row)
            if due and row.get('lease'):
                revision = row.get('revision') if due == row.get('idle_deadline') else None
                expiry[row['id']] = ExpiryContext(row['lease'], due, label(row), revision)

        def current(sid, context):
            if isinstance(context, ExpiryContext):
                latest = expiry.get(sid)
                return (latest is not None and latest.policy_key() == context.policy_key()
                        and 0 < latest.deadline - time.time() <= 300)
            return contexts.get(sid) == context

        if target and not current(target, target_context):
            # An older notification must never attach a newly detached session.
            target = ''
        queued[:] = [entry for entry in queued if not entry[2] or current(entry[2], entry[3])]
        for sid, message in tasks.events(rows):
            queued[:] = [entry for entry in queued if entry[2] != sid or isinstance(entry[3], ExpiryContext)]
            notify(heading() + ' #' + sid[:6], message, sid, contexts[sid])
        warned.intersection_update((sid, ctx.policy_key()) for sid, ctx in expiry.items())
        if not background:
            icon.setToolTip(heading() + ' (0)')
            menu.clear()
            menu.addAction(heading() + '…', lambda: reopen(target))
            deliver()
        if not background and (queued or any(i.get('ending') for i in rows) or time.monotonic() < until or
                               any(i.get('error') and not i.get('outcome') for i in rows)):
            return
        if not background:
            icon.hide()
            app.quit()
            return
        icon.setToolTip(f'{heading()} ({len(background)})')
        icon.show()
        menu.clear()
        enabled = [i for i in background if i.get('notifications', True)]
        due = alerts.forgotten(enabled, time.time())
        for idle in alerts.idle_shells(background, time.time()):
            if idle not in due and idle['id'] in contexts:
                notify(label(idle), tr('Shell 已空闲一小时', 'Shell idle for an hour', 'Shell inactif depuis une heure'),
                       idle['id'], contexts[idle['id']])
        if due:
            notify(heading(), tr('已在后台运行至少一天', 'Detached for at least one day',
                                          'Détachés depuis au moins un jour') + ' · ' + ', '.join(map(label, due)))
        soon = [i for i in background if i['deadline'] and i['deadline'] - time.time() <= 300]
        if soon:
            menu.addAction(tr('即将到期', 'Expiring soon', 'Expiration proche') + f' ({len(soon)}) +2 h',
                           lambda: extend_many(None, soon))
        limit = memory_limit(app_config.read_config())
        if alerts.memory_crossed(background, limit):
            notify(heading(), tr('后台总内存达到', 'Detached memory reached', 'Mémoire détachée à') + f' {limit} MiB')
        waiting = alerts.waiting_too_long([i for i in background if i.get('notifications', True)], time.monotonic())
        if waiting:
            notify(heading(), tr('可能已等待输入 15 分钟', 'May need input for 15 min',
                                           'Saisie attendue depuis 15 min') + ' · ' + ', '.join(map(label, waiting)))
        high = alerts.check(background, time.monotonic())
        if high:
            names = [label(i) for i in background if i['id'] in high]
            notify(heading(), tr('后台终端较多或资源占用较高', 'Many sessions or high resource use',
                                          'Nombre ou charge élevés') + ' · ' + (', '.join(names) or str(len(background))))
        for i in background:
            group = menu.addMenu(label(i) + '   ' + deadline(i))
            if i['deadline']:
                group.addAction('+2 h', lambda _, x=i: extend_session(None, x))
            if 'notifications' in i:
                toggle = group.addAction(tr('任务通知', 'Task notifications', 'Notifications de tâche'))
                toggle.setCheckable(True)
                toggle.setChecked(i['notifications'])
                toggle.triggered.connect(lambda checked, x=i: run_requests(
                    None, [(x['id'], 'notifications', dict(lease=x['lease'], enabled=checked))]))
            group.addAction(tr('接管', 'Attach', 'Reprendre'), lambda _, x=i: reopen(x['id'], x.get('detached_at')))
            group.addAction(tr('修改期限', 'Duration', 'Durée'), lambda _, x=i: renew(None, x['id'], x['ttl'], lease=x.get('lease'), expected=x['deadline']))
            group.addAction(tr('结束…', 'End…', 'Arrêter…'), lambda _, x=i: end_sessions(None, [x]))
            context = expiry.get(i['id'])
            key = i['id'], context.policy_key() if context else None
            if context and 0 < context.deadline - time.time() <= 300 and key not in warned:
                warned.add(key)
                message = (tr('即将空闲回收，点击取消回收', 'Idle cleanup soon. Click to cancel',
                              'Arrêt automatique imminent. Cliquez pour annuler') if context.idle_revision is not None else
                           tr('即将到期，点击续时 2 小时', 'Expiring soon. Click to extend by 2 h',
                              'Expiration proche. Cliquez pour prolonger de 2 h'))
                notify(label(i), message + ' · ' + deadline(i), i['id'], context)
        menu.addSeparator()
        menu.addAction(heading() + '…', lambda: reopen())
        menu.addAction(tr('结束全部后台终端…', 'End all detached…', 'Tout arrêter…'),
                       lambda: end_sessions(None, background, review=True))
        deliver()
    def open_notification():
        nonlocal target
        if target and isinstance(target_context, ExpiryContext):
            sid, context = target, target_context
            target = ''
            if context.idle_revision is not None:
                if confirm(None, context.title + '\n' + tr('取消本次空闲回收？原保活期限不变。',
                       'Cancel idle cleanup? The regular deadline remains.', 'Annuler l’arrêt automatique sans changer l’échéance ?')):
                    run_requests(None, [(sid, 'auto_idle', dict(lease=context.lease, enabled=False,
                                                                 revision=context.idle_revision))])
                return
            if confirm(None, context.title + '\n' + tr('从原到期时间续时两小时？', 'Extend the deadline by two hours?',
                                                       'Prolonger le délai de deux heures ?')):
                extend_session(None, dict(id=sid, lease=context.lease, deadline=context.deadline))
            return
        stamp = target_context.detached_at if isinstance(target_context, TaskContext) else None
        reopen(target, stamp)

    icon.messageClicked.connect(open_notification)
    app._refresh_sessions = poll(app, 'metrics', update, 3000, history=True)
    from PyQt6.QtCore import QFileSystemWatcher
    watcher = QFileSystemWatcher([str(host.directory())])
    watcher.directoryChanged.connect(lambda _: app._refresh_sessions())
    app.exec()


def open_requested(win, sid):
    sid, stamped, expected = sid.partition('@')
    if sid:
        try:
            info = host.request(sid, 'status')
            if not stamped or (detached(info) and info.get('lease') and str(info.get('detached_at')) == expected):
                locate(win, info)
                return
        except host.ERRORS:
            pass
    manager(win, sid)
