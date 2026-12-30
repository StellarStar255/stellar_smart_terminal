"""Navigation output markers through real window, terminal and delegate entry points."""
import os
import sys
import time
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QEvent, QModelIndex, QPoint, QPointF, Qt
from PyQt6.QtGui import QColor, QHelpEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QToolTip

from main_window import MainWindow
from utils import get_config_path
from window_navigator import NAV_ATTENTION_ROLE, NAV_OUTPUT_ROLE, WindowNavigatorPanel, _NAV_TIP_ROLE


_APP = None


def start_output_process(terminal, program, cwd=None):
    interpreter = sys.executable
    if os.name == 'nt':
        # The Windows venv launcher and pytest capture can redirect stdout.
        # Exercise the attached pseudoconsole, as a console application would.
        interpreter = sys._base_executable
        program = "import sys\nsys.stdout = open('CONOUT$', 'w', buffering=1)\n" + program
    terminal.start_process([interpreter, '-u', '-c', program], cwd=cwd)


def wait_for(check):
    deadline = time.monotonic() + 5
    while not check() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert check()


@pytest.fixture
def panels(tmp_path, monkeypatch, activate_test_window):
    global _APP
    monkeypatch.setenv('STELLAR_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(MainWindow, 'CONFIG_FILE', get_config_path())
    _APP = QApplication.instance() or QApplication([])
    first, second = MainWindow(), MainWindow()
    for window in (first, second):
        window.show()
    activate_test_window(second)
    floating = WindowNavigatorPanel()
    # Start undocked. A preceding test can leave the cursor away from the
    # default top-left position and trigger auto-hide during output assertions.
    floating.move(second.screen().availableGeometry().center() - floating.rect().center())
    embedded = WindowNavigatorPanel(parent=second, embedded=True, pin_to=second)
    # This fixture mounts the panel without the sidebar layout. Give both rows room.
    embedded.resize(embedded.sizeHint())
    with patch.object(MainWindow, '_global_window_navigator', floating):
        for nav in (floating, embedded):
            nav.show()
            nav._force_refresh()
        _APP.processEvents()
        floating.select_window(second)
        try:
            yield first, second, floating, embedded
        finally:
            for nav in (floating, embedded):
                nav.hide()
                nav.deleteLater()
            for window in (first, second):
                window._force_closing = True
                window.close()
                window.deleteLater()
            _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            _APP.processEvents()


def row(nav, window):
    listing = nav.window_list
    return next(listing.item(i) for i in range(listing.count())
                if listing.item(i).data(Qt.ItemDataRole.UserRole) == id(window))


def test_window_output_aggregates_and_follows_moving_pane(panels):
    first, second, floating, embedded = panels
    first._add_new_tab(tab_name='moving')
    moving = first.terminal
    staying = first.tab_terminals[0][0]
    changes = QSignalSpy(first.navigator_output_changed)
    original = row(floating, first)
    staying._process_output_text('one')
    moving._process_output_text('two')
    moving._process_output_text('more')
    assert len(changes) == 1
    assert row(floating, first) is original
    for nav in (floating, embedded):
        assert row(nav, first).data(NAV_OUTPUT_ROLE)
        assert not row(nav, second).data(NAV_OUTPUT_ROLE)
    assert second._move_pane_next_to(first, moving, second.terminal, Qt.Orientation.Horizontal, False)
    for nav in (floating, embedded):
        assert row(nav, first).data(NAV_OUTPUT_ROLE)
        assert row(nav, second).data(NAV_OUTPUT_ROLE)
    staying.stop_process()
    for nav in (floating, embedded):
        assert not row(nav, first).data(NAV_OUTPUT_ROLE)
        assert row(nav, second).data(NAV_OUTPUT_ROLE)
    moving.cleanup()
    assert not row(floating, second).data(NAV_OUTPUT_ROLE)
    assert not row(embedded, second).data(NAV_OUTPUT_ROLE)


def test_real_output_pulses_then_settles_and_green_takes_priority(panels, tmp_path):
    first, _, nav, _ = panels
    terminal = first.terminal
    listing = nav.window_list
    frames = QSignalSpy(listing._pulse_timer.timeout)
    release = tmp_path / 'release'
    program = ("import pathlib,time\nprint('start',flush=True)\n"
               "while not pathlib.Path('release').exists():\n"
               "    time.sleep(.25)\n    print('work',flush=True)\n"
               "time.sleep(10)")
    start_output_process(terminal, program, cwd=str(tmp_path))
    wait_for(lambda: bool(row(nav, first).data(NAV_OUTPUT_ROLE)))
    listing.scrollToItem(row(nav, first))

    def center_pixel():
        rect = listing.visualItemRect(row(nav, first))
        image = listing.viewport().grab().toImage()
        ratio = image.devicePixelRatio()
        x = min(rect.right(), listing.viewport().rect().right()) - 14
        return image.pixelColor(int(x * ratio), int(rect.center().y() * ratio))

    wait_for(lambda: len(frames) >= 2)
    pixels = []
    for _ in range(8):
        pixels.append(center_pixel().blue())
        QTest.qWait(100)
    assert max(pixels) - min(pixels) >= 12
    nav.search_input.setText('absent-from-the-window-list')
    QTest.qWait(180)
    assert not listing._pulse_timer.isActive()
    nav.search_input.clear()
    wait_for(listing._pulse_timer.isActive)
    nav.hide()
    assert not listing._pulse_timer.isActive()
    nav.show()
    wait_for(listing._pulse_timer.isActive)
    with patch('main_window.play_notify_sound'):
        first._request_nav_attention(terminal)
    wait_for(lambda: bool(row(nav, first).data(NAV_ATTENTION_ROLE)))
    assert center_pixel() == QColor('#2ecc71')
    QTest.qWait(180)
    assert not listing._pulse_timer.isActive()
    first._clear_nav_attention()
    wait_for(listing._pulse_timer.isActive)
    wait_for(lambda: 'work' in '\n'.join(terminal.screen.display))
    release.touch()
    QTest.qWait(450)
    assert row(nav, first).data(NAV_OUTPUT_ROLE)
    wait_for(lambda: not row(nav, first).data(NAV_OUTPUT_ROLE))
    assert terminal.is_running()
    assert not row(nav, first).data(NAV_ATTENTION_ROLE)
    QTest.qWait(180)
    assert not listing._pulse_timer.isActive()


def test_stowed_tab_tracks_live_output_across_visibility_changes(panels, tmp_path, activate_test_window, request):
    worker, viewed, nav, _ = panels
    tab = nav._edge_tab
    edge = 'right'
    # Re-activating the viewed window acknowledges its alerts on Cocoa.
    # Keep the outstanding alert in a separate background window.
    notifier = MainWindow()

    def close_notifier():
        notifier._force_closing = True
        notifier.close()
    request.addfinalizer(close_notifier)
    notifier.show()
    activate_test_window(viewed)
    nav.select_window(viewed)
    tab.stow(nav.screen(), edge, nav.frameGeometry())
    program = ("import time\nwhile True:\n"
               "    print('working', flush=True)\n    time.sleep(.15)")
    start_output_process(worker.terminal, program, cwd=str(tmp_path))
    wait_for(tab._pulse_timer.isActive)

    def pixel():
        image = tab.grab().toImage()
        point = (tab._marker_center() * image.devicePixelRatio()).toPoint()
        return image.pixelColor(point)

    samples = []
    for _ in range(12):
        samples.append(pixel().blue())
        QTest.qWait(100)
    assert max(samples) - min(samples) >= 12
    assert not nav.window_list._pulse_timer.isActive()

    with patch('main_window.play_notify_sound'):
        notifier._request_nav_attention(notifier.terminal)
    for edge in ('top', 'left', 'bottom', 'right') * 3:
        wait_for(lambda: pixel() == QColor('#2ecc71'))
        tab.reveal()
        assert nav.isVisible() and not tab._pulse_timer.isActive()
        tab.stow(nav.screen(), edge, nav.frameGeometry())
        assert tab.isVisible() and not tab._pulse_timer.isActive()

    nav._sync_floating_visibility(Qt.ApplicationState.ApplicationInactive)
    assert not tab.isVisible() and not tab._pulse_timer.isActive()
    notifier._clear_nav_attention()
    worker.set_window_output_marker_enabled(False)
    nav._sync_floating_visibility(Qt.ApplicationState.ApplicationActive)
    assert tab.isVisible() and not tab._pulse_timer.isActive()
    assert pixel() != QColor('#2ecc71')
    worker.set_window_output_marker_enabled(True)
    assert tab._pulse_timer.isActive()
    nav.select_window(worker)
    assert not tab._pulse_timer.isActive()
    nav.select_window(viewed)
    assert tab._pulse_timer.isActive()
    worker.terminal.stop_process()
    wait_for(lambda: not tab._pulse_timer.isActive())


def test_stowed_tab_updates_when_reporting_window_closes(panels, activate_test_window):
    worker, viewed, nav, _ = panels
    tab = nav._edge_tab
    extra = MainWindow()
    try:
        extra.show()
        activate_test_window(viewed)
        nav.select_window(viewed)
        tab.stow(nav.screen(), 'right', nav.frameGeometry())
        worker.terminal._process_output_text('first worker')
        # Model a worker that keeps producing output. Its normal idle
        # timeout can elapse during the unrelated window's close handlers.
        worker.terminal._activity_idle_timer.stop()
        extra.terminal._process_output_text('second worker')
        with patch('main_window.play_notify_sound'):
            extra._request_nav_attention(extra.terminal)
        assert tab._has_attention and not tab._pulse_timer.isActive()
        extra._force_closing = True
        extra.close()
        wait_for(lambda: extra not in nav._cached_windows and not tab._has_attention)
        assert row(nav, worker).data(NAV_OUTPUT_ROLE)
        assert tab._pulse_timer.isActive()
        worker.terminal.stop_process()
        wait_for(lambda: not tab._pulse_timer.isActive())
    finally:
        if not sip.isdeleted(extra) and extra.isVisible():
            extra._force_closing = True
            extra.close()


@pytest.mark.parametrize('has_replacement', [False, True])
def test_background_stowed_tab_survives_screen_removal(panels, has_replacement, activate_test_window):
    from PyQt6.QtCore import QObject, QRect, pyqtSignal

    worker, viewed, nav, _ = panels
    activate_test_window(viewed)
    remaining = nav.screen()

    class RemovedScreen(QObject):
        availableGeometryChanged = pyqtSignal(QRect)
        geometryChanged = pyqtSignal(QRect)

        def availableGeometry(self):
            return remaining.availableGeometry()

        def geometry(self):
            return remaining.geometry()

    removed = RemovedScreen()
    tab = nav._edge_tab
    tab.stow(removed, 'right', nav.frameGeometry())
    nav._sync_floating_visibility(Qt.ApplicationState.ApplicationInactive)
    worker.terminal._process_output_text('output while hidden')
    screens = [remaining] if has_replacement else []
    with patch.object(QApplication, 'screens', return_value=screens), patch.object(
            QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationInactive):
        tab.screen_removed(removed)
    assert tab.docked_screen is (remaining if has_replacement else None)
    sip.delete(removed)
    nav._sync_floating_visibility(Qt.ApplicationState.ApplicationActive)
    if has_replacement:
        assert tab.isVisible() and tab._pulse_timer.isActive()
        tab.reveal()
    assert nav.isVisible() and not tab._pulse_timer.isActive()


@pytest.mark.parametrize('attention', [False, True], ids=['output', 'attention'])
def test_long_title_leaves_clear_space_before_marker(panels, attention):
    source, _, _, nav = panels
    listing = nav.window_list
    nav.set_folded(False)
    listing.setFixedWidth(185)
    _APP.processEvents()
    item = row(nav, source)
    item.setText('█' * 80)
    item.setToolTip('Full window name')
    item.setForeground(QColor('white'))
    item.setBackground(QColor('black'))
    item.setData(NAV_OUTPUT_ROLE, False)
    item.setData(NAV_ATTENTION_ROLE, False)
    listing.doItemsLayout()
    title_width = listing.sizeHintForIndex(listing.indexFromItem(item)).width()
    item.setData(NAV_OUTPUT_ROLE, True)
    item.setData(NAV_ATTENTION_ROLE, attention)
    listing.doItemsLayout()
    listing.scrollToItem(item)
    scrollbar = listing.horizontalScrollBar()
    assert scrollbar.maximum() > 0
    assert listing.sizeHintForIndex(listing.indexFromItem(item)).width() >= title_width + 30
    for scroll in (0, scrollbar.maximum() // 2, scrollbar.maximum()):
        scrollbar.setValue(scroll)
        image = listing.viewport().grab().toImage()
        scale = image.devicePixelRatio()
        rect = listing.visualItemRect(item)
        center = QPoint(min(rect.right(), listing.viewport().rect().right()) - 14, rect.center().y())
        def pixel(x):
            return image.pixelColor(int(x * scale), int(center.y() * scale))
        assert pixel(center.x()) != QColor('black')
        assert any(pixel(x) == QColor('white') for x in range(12, center.x() - 16))
        assert all(pixel(x) == QColor('black') for x in range(center.x() - 16, center.x() - 4))
        with patch.object(listing.itemDelegate(), '_show_name_tip') as tooltip:
            listing.itemDelegate().show_clipped_tooltip(listing, item)
            tooltip.assert_called_once()


def test_folded_switcher_summarizes_other_windows_only(panels):
    source, host, _, nav = panels
    third = MainWindow()
    third.show()
    button = nav.window_menu_button

    def pixel():
        image = button.grab().toImage()
        center = button._dot_rect().center()
        scale = image.devicePixelRatio()
        return image.pixelColor(int(center.x() * scale), int(center.y() * scale))

    try:
        nav._force_refresh()
        nav.select_window(host)
        nav.set_folded(True)
        _APP.processEvents()
        idle = pixel()
        host.terminal._process_output_text('local activity')
        with patch('main_window.play_notify_sound'):
            host._request_nav_attention(host.terminal)
        assert pixel() == idle
        assert not button._pulse_timer.isActive()

        nav.search_input.setText('no matching windows')
        source.terminal._process_output_text('background activity')
        assert button._pulse_timer.isActive()
        assert not nav.window_list._pulse_timer.isActive()
        # Sample fixed times so the check doesn't depend on the machine's paint rate.
        with patch('window_navigator._output_pulse_alpha', return_value=0.45):
            dim = pixel()
        with patch('window_navigator._output_pulse_alpha', return_value=1.0):
            assert pixel() == nav.window_list.output_color
            assert pixel() != dim

        with patch('main_window.play_notify_sound'):
            third._request_nav_attention(third.terminal)
        wait_for(lambda: pixel() == QColor('#2ecc71'))
        # Measure the painted dot against the button edge independently of _dot_rect().
        image = button.grab().toImage()
        y = image.height() // 2
        last_green = max(x for x in range(image.width()) if image.pixelColor(x, y) == QColor('#2ecc71'))
        right_gap = (image.width() - 1 - last_green) / image.devicePixelRatio()
        assert 8 <= right_gap <= 11
        assert not button._pulse_timer.isActive()
        third._clear_nav_attention()
        assert button._pulse_timer.isActive()
        nav.set_folded(False)
        assert not button._pulse_timer.isActive()
        nav.set_folded(True)
        assert button._pulse_timer.isActive()
        host.showMinimized()
        wait_for(lambda: not button._pulse_timer.isActive())
        host.showNormal()
        wait_for(button._pulse_timer.isActive)
        source.terminal.stop_process()
        assert pixel() == idle
        assert not button._pulse_timer.isActive()
    finally:
        third._force_closing = True
        third.close()
        third.deleteLater()
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_folded_switcher_dot_is_vertically_centered(panels):
    source, host, _, nav = panels
    nav.select_window(host)
    nav.set_folded(True)
    button = nav.window_menu_button
    with patch('main_window.play_notify_sound'):
        source._request_nav_attention(source.terminal)

    green = QColor('#2ecc71')
    for height in (27, 28, 30):
        button.setFixedHeight(height)
        image = button.grab().toImage()
        x = next(x for x in range(image.width() - 1, -1, -1)
                 if image.pixelColor(x, image.height() // 2) == green)
        rows = [y for y in range(image.height()) if image.pixelColor(x, y) == green]
        top, bottom = rows[0], image.height() - 1 - rows[-1]
        # Fractional scaling can round the backing image height up by half a pixel.
        assert abs(top - bottom) <= (0 if image.devicePixelRatio().is_integer() else 1)


def test_attention_changes_preserve_rows_scroll_and_other_window_pulse(panels):
    first, second, nav, embedded = panels
    listing = nav.window_list
    listing.setFixedHeight(32)
    _APP.processEvents()
    last = listing.item(listing.count() - 1)
    listing.scrollToItem(last, listing.ScrollHint.PositionAtTop)
    position = listing.verticalScrollBar().value()
    assert position > 0
    first.terminal._process_output_text('running')
    second.terminal._process_output_text('also running')
    original = row(nav, first)
    with patch('main_window.play_notify_sound'):
        first._request_nav_attention(first.terminal)
    for panel in (nav, embedded):
        assert row(panel, first).data(NAV_ATTENTION_ROLE)
        assert row(panel, second).data(NAV_OUTPUT_ROLE)
    assert row(nav, first) is original
    assert listing.verticalScrollBar().value() == position
    first._clear_nav_attention()
    assert row(nav, first) is original
    assert listing.verticalScrollBar().value() == position
    assert not row(embedded, first).data(NAV_ATTENTION_ROLE)
    with patch.object(nav, '_refresh_window_list', wraps=nav._refresh_window_list) as refresh:
        nav._check_and_refresh()
        refresh.assert_not_called()


def test_pulse_tracks_reordered_row_font_size_and_scroll(panels):
    first, second, nav, _ = panels
    listing = nav.window_list
    listing.setFixedHeight(160)
    _APP.processEvents()
    first.terminal._process_output_text('working')
    # Keep the output active while checking row geometry and scrolling.
    first.terminal._activity_idle_timer.stop()
    item = row(nav, first)
    src = listing.row(item)
    dst = listing.count() if src == 0 else 0
    assert listing.model().moveRow(QModelIndex(), src, QModelIndex(), dst)
    _APP.processEvents()

    assert listing.row(row(nav, first)) != src

    def marker_center():
        rect = listing.visualItemRect(row(nav, first))
        return QPoint(min(rect.right(), listing.viewport().rect().right()) - 14, rect.center().y())

    assert listing._pulse_region.contains(marker_center())
    nav._font_size = 24
    nav._apply_list_font_size()
    _APP.processEvents()
    assert listing._pulse_region.contains(marker_center())
    listing.setFixedHeight(listing.sizeHintForRow(0) + listing.horizontalScrollBar().sizeHint().height()
                           + 2 * listing.frameWidth())
    listing.scrollToItem(row(nav, second), listing.ScrollHint.PositionAtTop)
    _APP.processEvents()
    assert not listing.viewport().rect().contains(marker_center())
    assert not listing._pulse_timer.isActive()
    listing.scrollToItem(row(nav, first), listing.ScrollHint.PositionAtTop)
    _APP.processEvents()
    assert listing._pulse_timer.isActive()
    assert listing._pulse_region.contains(marker_center())


def test_pulse_stops_when_only_edge_of_active_row_is_visible(panels):
    first, second, nav, _ = panels
    listing = nav.window_list
    listing.setVerticalScrollMode(listing.ScrollMode.ScrollPerPixel)
    listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    listing.setFixedHeight(listing.sizeHintForRow(0) + 2 * listing.frameWidth())
    _APP.processEvents()
    active = next(w for w in (first, second) if row(nav, w) is listing.item(0))
    nav.select_window(second if active is first else first)
    active.terminal._process_output_text('working')
    # Let Qt scroll to the selection before positioning the partially visible row.
    _APP.processEvents()
    rect = listing.visualItemRect(row(nav, active))
    listing.verticalScrollBar().setValue(listing.verticalScrollBar().value() + rect.bottom() - 1)
    # scrollContentsBy updates the pulse synchronously. A later focus event
    # can scroll the selected row back into view and replace this geometry.
    rect = listing.visualItemRect(row(nav, active))
    assert rect.intersects(listing.viewport().rect()) and rect.center().y() + 5 < 0
    assert not listing._pulse_timer.isActive()
    listing.verticalScrollBar().setValue(0)
    assert listing._pulse_timer.isActive()


@pytest.mark.parametrize('embedded_panel', [False, True], ids=['hide-floating-panel', 'minimize-host-window'])
def test_background_navigator_tracks_new_output_without_animating(panels, embedded_panel):
    source, host, floating, embedded = panels
    nav = embedded if embedded_panel else floating
    conceal = host.showMinimized if embedded_panel else floating.hide
    restore = host.showNormal if embedded_panel else floating.show
    concealed = host.isMinimized if embedded_panel else floating.isHidden
    other = floating if embedded_panel else embedded
    conceal()
    wait_for(concealed)
    _APP.processEvents()
    ticks = QSignalSpy(nav.window_list._pulse_timer.timeout)
    program = "import time\nwhile True:\n print('working', flush=True)\n time.sleep(.05)"
    start_output_process(source.terminal, program)
    wait_for(lambda: bool(row(nav, source).data(NAV_OUTPUT_ROLE)))
    QTest.qWait(200)
    assert len(ticks) == 0
    # Minimizing the host can bring the output-producing window to the front.
    assert other.window_list._pulse_timer.isActive() == (other.window_list.viewed_window_id != id(source))
    assert not nav.window_list._pulse_timer.isActive()
    restore()
    wait_for(nav.window_list._pulse_timer.isActive)
    conceal()
    wait_for(concealed)
    wait_for(lambda: not nav.window_list._pulse_timer.isActive())
    source.terminal.stop_process()
    restore()
    _APP.processEvents()
    assert not row(nav, source).data(NAV_OUTPUT_ROLE)
    assert not nav.window_list._pulse_timer.isActive()


def test_split_pane_key_acknowledges_only_its_own_navigation_alert(panels):
    window, _, floating, embedded = panels
    window._split_current_tab()
    left, right = window.tab_terminals[window.tab_widget.currentIndex()]
    attention = QSignalSpy(window.navigator_attention_changed)
    with patch('main_window.play_notify_sound') as sound:
        left._process_output_text('left\a')
        right._process_output_text('right\a')
        right._process_output_text('more work')
        QTest.keyClick(left, Qt.Key.Key_Shift)
        for panel in (embedded, floating):
            assert row(panel, window).data(NAV_ATTENTION_ROLE)
            assert not panel.window_list._pulse_timer.isActive()
        QTest.keyClick(right, Qt.Key.Key_Shift)
        for panel in (embedded, floating):
            assert not row(panel, window).data(NAV_ATTENTION_ROLE)
            assert panel.window_list._pulse_timer.isActive()
        assert list(attention) == [[True], [False]]
        sound.assert_called_once()


def test_terminal_key_preserves_overlapping_git_navigation_alert(panels):
    window, _, nav, _ = panels
    terminal = window.terminal
    with patch('main_window.play_notify_sound'):
        terminal._process_output_text('waiting\a')
        window._request_nav_attention()  # Git completion
        QTest.keyClick(terminal, Qt.Key.Key_Shift)
        assert row(nav, window).data(NAV_ATTENTION_ROLE)
        with patch.object(window, 'isActiveWindow', return_value=True):
            window._add_new_tab(tab_name='reviewed')
        assert not row(nav, window).data(NAV_ATTENTION_ROLE)


def test_queued_terminal_alerts_are_discarded_when_window_closes(panels):
    from threading import Thread

    window = MainWindow()
    terminal = window.terminal

    def notify():
        terminal.interaction_requested.emit()
        terminal.attention_requested.emit()
        terminal.alert_matched.emit('ERROR')

    with patch('main_window.play_notify_sound') as sound:
        worker = Thread(target=notify)
        worker.start()
        worker.join()
        window._force_closing = True
        window.close()
        window.deleteLater()
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        _APP.processEvents()
        sound.assert_not_called()


def test_viewed_window_suppresses_only_output_marker(panels):
    first, second, floating, embedded = panels
    _APP.setActiveWindow(first)
    def marker_color():
        listing = floating.window_list
        rect = listing.visualItemRect(row(floating, first))
        image = listing.viewport().grab().toImage()
        x = min(rect.right(), listing.viewport().rect().right()) - 14
        ratio = image.devicePixelRatio()
        return image.pixelColor(int(x * ratio), int(rect.center().y() * ratio))

    idle_color = marker_color()
    first.terminal._process_output_text('working')
    assert marker_color() == idle_color
    assert not floating.window_list._pulse_timer.isActive()
    assert embedded.window_list._pulse_timer.isActive()
    with patch('main_window.play_notify_sound'):
        first._request_nav_attention(first.terminal)
    assert marker_color() == QColor('#2ecc71')
    first._clear_nav_attention()
    _APP.setActiveWindow(second)
    assert floating.window_list._pulse_timer.isActive()
    first.terminal.stop_process()
    second.terminal._process_output_text('still working')
    assert not floating.window_list._pulse_timer.isActive()
    assert not embedded.window_list._pulse_timer.isActive()
    floating.select_window(first)
    assert floating.window_list._pulse_timer.isActive()


def test_output_dot_mutes_target_pane_or_window_and_restores_choices(panels):
    from PyQt6.QtGui import QContextMenuEvent
    from PyQt6.QtWidgets import QMenu
    import app_config
    from i18n import t

    first, second, nav, embedded = panels
    monitor = first.terminal
    first._add_new_tab(tab_name='other')
    other = first.terminal
    monitor._process_output_text('GPU usage')
    second.terminal._process_output_text('other window')

    def click_action(key, expected):
        def choose(menu, *_):
            action = next(a for a in menu.actions() if a.text() == t(key))
            assert action.isChecked() is expected
            action.trigger()
            return action
        return patch.object(QMenu, 'exec', choose)

    def toggle_window(expected):
        with click_action('window.output_marker', expected):
            pos = nav.window_list.visualItemRect(row(nav, first)).center()
            nav._show_window_context_menu(pos)

    def check_first(active):
        for panel in (nav, embedded):
            assert row(panel, first).data(NAV_OUTPUT_ROLE) is active
            assert row(panel, second).data(NAV_OUTPUT_ROLE)

    with click_action('ctx.terminal_output_marker', True):
        monitor.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(5, 5)))
    monitor._process_output_text('GPU usage again')
    check_first(False)
    other._process_output_text('important job')
    check_first(True)
    toggle_window(True)
    check_first(False)
    with patch('main_window.play_notify_sound'):
        first._request_nav_attention(other)
    assert row(nav, first).data(NAV_ATTENTION_ROLE)
    first._clear_nav_attention()
    for panel in (nav, embedded):
        panel._force_refresh()
    check_first(False)
    first._write_workspace_snapshot()
    entries = app_config.read_config()['workspace_snapshot']['windows']
    saved = next(entry for entry in entries if entry['window_id'] == first._workspace_id)
    assert saved['output_marker_enabled'] is False
    assert saved['tabs'][0]['output_marker_enabled'] is False
    assert next(e for e in entries if e['window_id'] == second._workspace_id)['output_marker_enabled']
    toggle_window(False)
    check_first(True)
    other.stop_process()
    check_first(False)
    monitor.set_output_marker_enabled(True)
    check_first(True)
    first._apply_restored_window_state(dict(saved, current_tab=0))
    check_first(False)
    assert not monitor.output_marker_enabled
    assert not first.window_output_marker_enabled


def test_muted_output_pane_keeps_preference_across_window_move(panels):
    source, target, floating, embedded = panels
    source._add_new_tab(tab_name='monitor')
    monitor = source.terminal
    monitor._process_output_text('GPU status')
    monitor.set_output_marker_enabled(False)
    target.set_window_output_marker_enabled(False)
    assert target._move_pane_next_to(source, monitor, target.terminal, Qt.Orientation.Horizontal, False)
    target.set_window_output_marker_enabled(True)
    monitor._process_output_text('next GPU status')
    for panel in (floating, embedded):
        assert not row(panel, source).data(NAV_OUTPUT_ROLE)
        assert not row(panel, target).data(NAV_OUTPUT_ROLE)
    monitor.set_output_marker_enabled(True)
    for panel in (floating, embedded):
        assert row(panel, target).data(NAV_OUTPUT_ROLE)
        assert not row(panel, source).data(NAV_OUTPUT_ROLE)


def test_output_dot_actions_on_tab_and_split_headers(panels):
    from PyQt6.QtWidgets import QMenu
    from i18n import t
    win = panels[0]
    first = win.terminal
    bar = win.tab_widget.tabBar()

    def choose(menu, *_):
        action = next(action for action in menu.actions() if action.text() == t(key))
        action.trigger()

    key = 'ctx.terminal_output_marker'
    with patch.object(QMenu, 'exec', choose):
        win._show_tab_context_menu(bar.tabRect(0).center())
    assert not first.output_marker_enabled
    win._split_current_tab()
    first, second = win.tab_terminals[0]
    key = 'pane.output_marker'
    with patch.object(QMenu, 'exec', choose):
        win._show_pane_menu(second, QPoint(20, 20))
    assert not first.output_marker_enabled and not second.output_marker_enabled
    win._add_new_tab(tab_name='unrelated')
    unrelated = win.terminal

    def choose_split(menu, *_):
        dots = next(a.menu() for a in menu.actions() if a.text() == t('tab.output_markers'))
        dots.actions()[choice].trigger()

    for choice, states in [(-1, (False, True)), (0, (False, False)), (0, (True, True))]:
        with patch.object(QMenu, 'exec', choose_split):
            win._show_tab_context_menu(bar.tabRect(0).center())
        assert (first.output_marker_enabled, second.output_marker_enabled) == states
        assert unrelated.output_marker_enabled


def test_idle_codex_repaint_does_not_light_window_dot(panels):
    first, _, floating, embedded = panels
    term = first.terminal
    frame = b'\x1b[HAsk Codex to do anything'
    term._on_output(frame)
    assert first.has_nav_output
    term._on_activity_settled()
    for packet in (b'\x1b[?25l', b'\x1b[6', b'n', frame, b'\x1b[2K', frame,
                   b'\x1b[H\x1b[2K\x1b[32mAsk Codex to do anything\x1b[m'):
        term._on_output(packet)
        assert not first.has_nav_output
        for nav in (floating, embedded):
            assert not row(nav, first).data(NAV_OUTPUT_ROLE)
    term._on_output(b'\x1b[HWorking on your request')
    assert first.has_nav_output
    term._on_output(b'\x1b[?25h')
    assert first.has_nav_output


def test_idle_codex_model_footer_changes_without_marking_output(panels):
    first, _, _, _ = panels
    term = first.terminal
    y = term.screen.lines - 1
    term._process_output_text(f'\x1b[?1049h\x1b[{y-2};1H› Ask Codex to do anything'
                              f'\x1b[{y};1H  GPT-6.2-Astra default · ~/project')
    term._on_activity_settled()
    term._process_output_text(f'\x1b[{y};1H\x1b[2K  GPT-6.2-Astra medium · ~/project')
    assert not first.has_nav_output
    term._process_output_text('\x1b[1;1HHere is your result')
    assert first.has_nav_output


def test_background_codex_composer_animation_after_startup(panels):
    first, _, floating, embedded = panels
    term = first.terminal
    term._update_terminal_size()
    # The startup toolbar can still be wrapping. Reserve a distinct row above
    # the prompt so a cursor move never clamps onto the prompt's first line.
    wait_for(lambda: term.screen.lines >= 8 and not term._resize_pending)
    y = term.screen.lines - 5
    term._process_output_text(f'\x1b[?1049h\x1b[{y};1H› Ask Codex to do anything')
    wait_for(lambda: not first.has_nav_output)
    for particle in ('⠁', '⠠', '⢀', ' '):
        for line, column in ((y - 1, 3), (y, 2), (y + 1, 5)):
            term._process_output_text(f'\x1b[{line};{column}H{particle}')
            assert not first.has_nav_output
        for nav in (floating, embedded):
            assert not row(nav, first).data(NAV_OUTPUT_ROLE)
    term._process_output_text(f'\x1b[{y+3};1H⠁')
    assert first.has_nav_output
    term._on_activity_settled()
    term._process_output_text(f'\x1b[{y};3Hnew input')
    assert first.has_nav_output


def test_search_prefers_names_without_reordering(panels, tmp_path):
    first, second, floating, embedded = panels
    for nav in (floating, embedded):
        nav._compact_mode = True
        nav._sort_mode = 'manual'
        nav._persisted_order = [first._workspace_id, second._workspace_id]
        for early, later in [('notes', 'lake_atlas'), ('lake_atlas', 'atlas_maps'),
                             ('atlas_maps', 'atlas'), ('atlas_east', 'atlas_west')]:
            first._window_cwd = str(tmp_path / 'atlas' / early)
            second._window_cwd = str(tmp_path / 'survey' / later)
            nav.search_input.clear()
            nav._force_refresh()
            listing = nav.window_list
            before = [listing.item(i).text() for i in range(listing.count())]
            assert listing.item(0) is row(nav, first)
            nav.search_input.setText('ATLAS')
            preferred = first if early == 'atlas_east' else second
            assert listing.currentItem() is row(nav, preferred)
            assert [listing.item(i).text() for i in range(listing.count())] == before
            assert not row(nav, first).isHidden() and not row(nav, second).isHidden()


def test_navigator_search_matches_alias_title_and_path_together(panels, tmp_path):
    first, second, floating, embedded = panels
    first._window_cwd = str(tmp_path / 'Field Atlas' / 'orchids')
    second._window_cwd = str(tmp_path / 'Marine' / 'coral')
    first.setWindowTitle('Greenhouse')
    for nav in (floating, embedded):
        nav._compact_mode = True
        nav._folder_aliases = {nav._folder_key(first): 'Bloom'}
        nav._force_refresh()
        for query in ('bloom ATLAS greenhouse', first._window_cwd, r'Atlas\orchids'):
            nav.search_input.setText(query)
            assert nav.window_list.currentItem() is row(nav, first)
            assert row(nav, second).isHidden()
        nav.search_input.setText('Bloom greenhouse')
    first.setWindowTitle('Nursery')
    for nav in (floating, embedded):
        assert nav.window_list.currentItem() is None
        assert not nav._no_matches.isHidden()
    first.setWindowTitle('Greenhouse')
    for nav in (floating, embedded):
        assert nav.window_list.currentItem() is row(nav, first)
        assert nav._no_matches.isHidden()


def test_shared_directory_tracks_active_tab_without_renumbering(panels, tmp_path):
    first, second, floating, embedded = panels
    directory = tmp_path / 'herbarium'
    directory.mkdir()
    for window, title in ((first, 'Leaves'), (second, 'Flowers')):
        window.working_dir_combo.setCurrentText(str(directory))
        window._apply_working_dir()
        window._apply_tab_name(window.tab_widget.currentIndex(), title)
    for nav in (floating, embedded):
        nav._compact_mode = True
        nav._force_refresh()
        assert row(nav, first).text().endswith('herbarium · Leaves')
        assert row(nav, second).text().endswith('herbarium · Flowers')
    original = row(floating, first)
    first._apply_tab_name(first.tab_widget.currentIndex(), 'Seeds')
    assert row(floating, first) is original
    assert original.text().endswith('herbarium · Seeds')
    assert row(embedded, first).text().endswith('herbarium · Seeds')
    first._add_new_tab(tab_name='Ferns', tab_cwd=str(directory))
    assert row(floating, first).text().endswith('herbarium · Ferns')
    first.tab_widget.setCurrentIndex(0)
    assert row(floating, first).text().endswith('herbarium · Seeds')
    second._window_cwd = str(tmp_path / 'meadow')
    floating._check_and_refresh()
    assert row(floating, first).text().endswith('. herbarium')


def test_duplicate_directories_show_distinguishing_parents(panels, tmp_path):
    first, second, floating, embedded = panels
    first._window_cwd = str(tmp_path / 'A & B' / 'tools' / 'server')
    second._window_cwd = str(tmp_path / 'Garden' / 'tools' / 'server')
    for nav in (floating, embedded):
        nav._compact_mode = True
        nav._force_refresh()
        assert row(nav, first).text().endswith('server · ' + os.path.join('A & B', 'tools'))
        assert row(nav, second).text().endswith('server · ' + os.path.join('Garden', 'tools'))
        # The keycap and path are rendered as separate plain-text labels.
        assert row(nav, first).data(_NAV_TIP_ROLE)[1] == first._window_cwd
        assert row(nav, first).toolTip().endswith(first._window_cwd)
        nav.search_input.setText('garden')
        assert row(nav, first).isHidden()
        assert nav.window_list.currentItem() is row(nav, second)
    second._window_cwd = str(tmp_path / 'Orchard' / 'server')
    for nav in (floating, embedded):
        nav._check_and_refresh()
        assert row(nav, first).text().endswith('server · tools')
        assert row(nav, second).text().endswith('server · Orchard')
        assert not nav._no_matches.isHidden()
    second._window_cwd = str(tmp_path / 'Orchard' / 'client')
    for nav in (floating, embedded):
        nav._check_and_refresh()
        assert row(nav, first).text().endswith('. server')
        assert row(nav, second).text().endswith('. client')


def test_folder_alias_menu_persists_and_follows_directory(panels, tmp_path):
    from PyQt6.QtWidgets import QInputDialog, QMenu
    from i18n import t

    first, second, floating, _ = panels
    folder = tmp_path / 'project'
    first._window_cwd = second._window_cwd = str(folder)
    floating._force_refresh()

    def rename(value, accepted=True):
        def choose(menu, *_):
            return next(a for a in menu.actions() if a.text() == t('window.folder_alias'))
        with patch.object(QMenu, 'exec', choose), patch.object(
                QInputDialog, 'getText', return_value=(value, accepted)):
            pos = floating.window_list.visualItemRect(row(floating, first)).center()
            floating._show_window_context_menu(pos)

    rename('  训练服务器  ')
    for window in (first, second):
        assert row(floating, window).text().endswith('训练服务器')
    reopened = WindowNavigatorPanel()
    try:
        reopened._force_refresh()
        assert row(reopened, first).text().endswith('训练服务器')
        second._window_cwd = str(tmp_path / 'other' / 'project')
        floating._check_and_refresh()
        assert not row(floating, second).text().endswith('训练服务器')
        rename('cancelled', False)
        assert row(floating, first).text().endswith('训练服务器')
        rename(' ')
        assert not row(floating, first).text().endswith('训练服务器')
    finally:
        reopened.deleteLater()


def test_output_pulse_belongs_to_window_across_navigators(panels):
    from window_navigator import _NAV_PULSE_ROLE, _output_pulse_alpha

    first, second, floating, embedded = panels

    def samples(nav, window):
        seed = row(nav, window).data(_NAV_PULSE_ROLE)
        return [_output_pulse_alpha(seed, elapsed / 10) for elapsed in range(60)]

    first_frames = samples(floating, first)
    second_frames = samples(floating, second)
    assert first_frames != second_frames
    floating.search_input.setText('temporarily hidden')
    floating._force_refresh()
    floating.search_input.clear()
    for nav in (embedded, floating):
        assert samples(nav, first) == first_frames
        assert samples(nav, second) == second_frames


def test_pending_alert_moves_with_pane_and_clears_on_close(panels):
    first, second, floating, embedded = panels
    first._add_new_tab(tab_name='Botany')
    moving = first.terminal
    with patch('main_window.play_notify_sound') as sound:
        moving._process_output_text('review\a')
        assert first._nav_attention
        assert second._move_pane_next_to(first, moving, second.terminal, Qt.Orientation.Horizontal, False)
        for nav in (floating, embedded):
            assert not row(nav, first).data(NAV_ATTENTION_ROLE)
            assert row(nav, second).data(NAV_ATTENTION_ROLE)
        assert sound.call_count == 1
        moving.cleanup()
        for nav in (floating, embedded):
            assert not row(nav, second).data(NAV_ATTENTION_ROLE)


def test_closing_background_tab_drops_only_its_own_alert(panels):
    window, _, nav, _ = panels
    first = window.terminal
    window._add_new_tab(tab_name='Orchard')
    second = window.terminal
    with patch('main_window.play_notify_sound'):
        first._process_output_text('first\a')
        second._process_output_text('second\a')
        window._close_tab(0)
        assert list(window._nav_attention_terms) == [second]
        window._close_tab(0)
        assert not row(nav, window).data(NAV_ATTENTION_ROLE)


def test_waiting_marker_tracks_theme_across_views(panels):
    source, host, nav, embedded = panels
    waiting = source.terminal
    source._add_new_tab(tab_name='Garden')
    with patch('main_window.play_notify_sound'):
        source._on_terminal_interaction(waiting)
    embedded.select_window(host)
    embedded.set_folded(True)
    tab = nav._edge_tab
    tab.stow(nav.screen(), 'right', nav.frameGeometry())

    def pixel(widget, point):
        image = widget.grab().toImage()
        return image.pixelColor((QPointF(point) * image.devicePixelRatio()).toPoint()).name()

    for theme, expected in (('暗夜紫', '#38bdf8'), ('浅色', '#0369a1'), ('午夜黑', '#38bdf8')):
        source._apply_theme_to_all_windows(theme)
        embedded.apply_theme(source.THEMES[theme])
        _APP.processEvents()
        assert source._tab_badge_color(0) == expected
        assert pixel(tab, tab._marker_center()) == expected
        listing = nav.window_list
        rect = listing.visualItemRect(row(nav, source))
        x = min(rect.right(), listing.viewport().rect().right()) - 14
        assert pixel(listing.viewport(), QPoint(x, rect.center().y())) == expected
        button = embedded.window_menu_button
        assert pixel(button, button._dot_rect().center()) == expected
        button.click()
        menu = embedded._folded_menu
        try:
            action = next(a for a in menu.actions() if a.data() == id(source))
            rect = menu.actionGeometry(action)
            assert pixel(menu, QPoint(rect.right() - 14, rect.center().y())) == expected
        finally:
            menu.close()


def test_marker_priority_and_color_fall_back_per_task(panels):
    window, viewed, nav, embedded = panels
    tab = nav._edge_tab
    nav.select_window(viewed)
    embedded.select_window(viewed)
    tab.stow(nav.screen(), 'right', nav.frameGeometry())
    done = window.terminal
    window._add_new_tab(tab_name='Seedlings')
    waiting = window.terminal
    window._add_new_tab(tab_name='Ferns')
    alert = window.terminal

    def check(level, color):
        for panel in (nav, embedded):
            assert row(panel, window).data(NAV_ATTENTION_ROLE) == level
        tab._fade.setCurrentTime(tab._fade.duration())
        image = tab.grab().toImage()
        assert image.pixelColor((tab._marker_center() * image.devicePixelRatio()).toPoint()) == QColor(color)

    with patch('main_window.play_notify_sound') as sound:
        window._on_terminal_attention(done)
        check(1, '#2ecc71')
        window._on_terminal_interaction(waiting)
        check(2, '#38bdf8')
        window._on_terminal_alert(alert, 'sample')
        window._on_terminal_attention(alert)
        check(3, '#ef4444')
        QTest.keyClick(alert, Qt.Key.Key_Shift)
        check(2, '#38bdf8')
        QTest.keyClick(waiting, Qt.Key.Key_Shift)
        check(1, '#2ecc71')
        sound.assert_called_once()


@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom'])
def test_edge_click_follows_priority_to_exact_pane(panels, activate_test_window, edge):
    window, other, panel, _ = panels
    window._split_current_tab()
    left, right = window.tab_terminals[window.tab_widget.currentIndex()]
    window._add_new_tab(tab_name='Garden')
    done = window.terminal
    activate_test_window(other)
    panel.select_window(other)
    tab = panel._edge_tab
    tab.stow(panel.screen(), edge, panel.frameGeometry())
    with patch('main_window.play_notify_sound'):
        window._request_nav_attention(done)
        window._on_terminal_interaction(left)
        window._on_terminal_alert(right, 'example')
    point = tab._marker_center().toPoint()
    axis = {'left': QPoint(-1, 0), 'right': QPoint(1, 0),
            'top': QPoint(0, -1), 'bottom': QPoint(0, 1)}[edge]
    assert tab._in_marker_slot(point + axis * 10)
    assert not tab._in_marker_slot(point + QPoint(8, 8))
    tab._stow_pointer = None
    with patch.object(tab, 'reveal') as reveal:
        for distance in range(18, 0, -1):
            tab._hover_reveal(tab.mapToGlobal(point - axis * distance))
        tab._hover_reveal(tab.mapToGlobal(point + axis * 10))
        reveal.assert_not_called()
        tab._hover_reveal(tab.mapToGlobal(point + axis * 11))
        reveal.assert_called_once()
    for term, remaining in [(right, 2), (left, 1), (done, 0)]:
        point = tab._marker_center().toPoint()
        tab._hover_reveal(tab.mapToGlobal(point))
        assert tab.isVisible()
        QTest.mouseClick(tab, Qt.MouseButton.LeftButton, pos=point)
        wait_for(lambda: term.hasFocus())
        assert window.terminal is term
        assert len(window._nav_attention_terms) == remaining
        assert term not in window._nav_attention_terms
    assert not tab._has_attention
    QTest.mouseClick(tab, Qt.MouseButton.LeftButton)
    wait_for(panel.isVisible)


def test_switching_tabs_does_not_clear_unvisited_tasks(panels, activate_test_window):
    window, other, nav, _ = panels
    window._split_current_tab()
    first, second = window.tab_terminals[0]
    window._add_new_tab(tab_name='Fixtures')
    window._add_new_tab(tab_name='Review')
    activate_test_window(other)
    with patch('main_window.play_notify_sound'):
        window._on_terminal_alert(second, 'example')
        window._on_terminal_interaction(first)
        window._on_terminal_attention(second)
    assert window._tab_badge_color(0) == '#ef4444'
    activate_test_window(window)
    assert row(nav, window).data(NAV_ATTENTION_ROLE) == 3
    window.tab_widget.setCurrentIndex(1)
    assert len(window._nav_attention_terms) == 2
    window.tab_widget.setCurrentIndex(0)
    assert list(window._nav_attention_terms) == [second]
    QTest.mouseClick(second, Qt.MouseButton.LeftButton)
    assert not row(nav, window).data(NAV_ATTENTION_ROLE)


def test_cmd_shift_tab_acknowledges_only_restored_split(panels, activate_test_window):
    window, other, _, _ = panels
    activate_test_window(window)
    window._split_current_tab()
    first, second = window.tab_terminals[0]
    second.setFocus()
    assert QApplication.focusWidget() is second
    window._add_new_tab(tab_name='Review')
    activate_test_window(other)
    with patch('main_window.play_notify_sound'):
        window._on_terminal_alert(first, 'example')
        window._on_terminal_interaction(second)
    activate_test_window(window)
    assert set(window._nav_attention_terms) == {first, second}
    window._prev_tab()
    assert QApplication.focusWidget() is second
    assert list(window._nav_attention_terms) == [first]


def test_edge_overview_counts_panes_and_respects_output_settings(panels, activate_test_window):
    from i18n import t
    window, viewed, panel, _ = panels
    first = window.terminal
    window._add_new_tab(tab_name='Catalog')
    second = window.terminal
    activate_test_window(viewed)
    panel.select_window(viewed)
    tab = panel._edge_tab
    tab.stow(panel.screen(), 'right', panel.frameGeometry())
    first._process_output_text('iris')
    second._process_output_text('lily')
    def check_hint(*entries):
        lines = [f"{t('window.task_' + kind)}  {count}" for kind, count in entries]
        if any(kind != 'output' for kind, count in entries):
            lines.extend(('', t('window.next_task')))
        assert tab.accessibleDescription() == '\n'.join(lines)
        assert tab.toolTip().count('●') == len(entries)
        for kind, count in entries:
            assert t('window.task_' + kind) in tab.toolTip()
            assert f'<b>{count}</b>' in tab.toolTip()

    check_hint(('output', 2))
    tab._hover_reveal(tab.mapToGlobal(tab._marker_center().toPoint()))
    assert tab.isVisible()
    with patch('main_window.play_notify_sound'):
        window._on_terminal_interaction(first)
    check_hint(('waiting', 1), ('output', 1))
    assert not tab._pulse_timer.isActive()
    assert t('window.next_task') in tab.toolTip()
    point = tab._marker_center().toPoint()
    try:
        QApplication.sendEvent(tab, QHelpEvent(QEvent.Type.ToolTip, point, tab.mapToGlobal(point)))
        wait_for(lambda: QToolTip.isVisible() and QToolTip.text() == tab.toolTip())
        assert tab.isVisible() and not panel.isVisible()
        with patch('window_navigator.QCursor.pos', return_value=tab.mapToGlobal(point)):
            window.set_window_output_marker_enabled(False)
            check_hint(('waiting', 1))
            _APP.processEvents()
            assert QToolTip.text() == tab.toolTip()
    finally:
        QToolTip.hideText()
    assert not tab._pulse_timer.isActive()
    check_hint(('waiting', 1))
    with patch('main_window.play_notify_sound'):
        window._request_nav_attention()
        window._on_terminal_alert(second, 'example')
    check_hint(('alert', 1), ('waiting', 1), ('done', 1))
    window._clear_nav_attention()
    check_hint()
    assert tab.toolTip() == tab.accessibleName()


def test_single_marker_does_not_restore_ended_output_or_keep_old_click_target(panels):
    worker, host, panel, _ = panels
    panel.select_window(host)
    tab = panel._edge_tab
    tab.stow(panel.screen(), 'right', panel.frameGeometry())
    worker._set_nav_output(worker.terminal, True)
    assert tab._pulse_timer.isActive()
    with patch('main_window.play_notify_sound'):
        host._request_nav_attention(host.terminal)
        worker._set_nav_output(worker.terminal, False)
        host._clear_nav_attention()
        assert not tab._has_attention and not tab._pulse_timer.isActive()
        host._request_nav_attention(host.terminal)
    assert tab._has_attention
    old_point = QPoint(tab.width() // 2, tab.height() // 2 - 20)
    with patch.object(panel, '_jump_to_task') as jump:
        QTest.mouseClick(tab, Qt.MouseButton.LeftButton, pos=old_point)
        jump.assert_not_called()
        assert panel.isVisible()


def test_marker_fades_from_visible_color_when_priority_changes(panels):
    worker, host, panel, _ = panels
    panel.select_window(host)
    tab = panel._edge_tab
    tab.stow(panel.screen(), 'right', panel.frameGeometry())
    fade = tab._fade

    def pixel():
        image = tab.grab().toImage()
        return image.pixelColor((tab._marker_center() * image.devicePixelRatio()).toPoint())

    idle = pixel()
    with patch('main_window.play_notify_sound'):
        worker._request_nav_attention(worker.terminal)
        assert fade.duration() == 180
        fade.setCurrentTime(90)
        middle = pixel()
        assert middle not in (idle, QColor('#2ecc71'))
        worker._on_terminal_interaction(worker.terminal)
        assert pixel() == middle
        fade.setCurrentTime(90)
        assert pixel() not in (middle, QColor('#38bdf8'))
        wait_for(lambda: fade.state() == fade.State.Stopped)
        assert pixel() == QColor('#38bdf8')
        worker._clear_nav_attention()
        fade.setCurrentTime(90)
        assert pixel() not in (idle, QColor('#38bdf8'))
        wait_for(lambda: pixel() == idle)
        worker._request_nav_attention(worker.terminal)
        tab.reveal()
        assert fade.state() == fade.State.Stopped


def test_repeated_same_color_clicks_shrink_and_restore_marker(panels):
    worker, host, panel, _ = panels
    panel.select_window(host)
    tab = panel._edge_tab
    tab.stow(panel.screen(), 'right', panel.frameGeometry())
    with patch('main_window.play_notify_sound'):
        worker._request_nav_attention(worker.terminal)
    point = tab._marker_center().toPoint()
    animation = tab._click_animation
    wait_for(lambda: tab._fade.state() == tab._fade.State.Stopped)
    baseline = tab.grab().toImage()
    with patch.object(panel, '_jump_to_task') as jump:
        for _ in range(2):
            QTest.mouseClick(tab, Qt.MouseButton.LeftButton, pos=point)
            assert animation.currentTime() < 50
            animation.setCurrentTime(52)
            assert tab.grab().toImage() != baseline
        assert jump.call_count == 2
    wait_for(lambda: animation.state() == animation.State.Stopped)
    assert tab.grab().toImage() == baseline
    tab.reveal()
    assert animation.currentTime() == 0


def test_edge_click_follows_priority_across_windows(panels, activate_test_window):
    first, second, panel, _ = panels
    done, error = first.terminal, second.terminal
    first._add_new_tab(tab_name='Draft')
    second._add_new_tab(tab_name='Preview')
    activate_test_window(first)
    panel.select_window(first)
    tab = panel._edge_tab
    tab.stow(panel.screen(), 'right', panel.frameGeometry())
    with patch('main_window.play_notify_sound'):
        first._request_nav_attention(done)
        second._on_terminal_alert(error, 'example')
    for term, priority in [(error, 3), (done, 1)]:
        assert tab._has_attention == priority
        QTest.mouseClick(tab, Qt.MouseButton.LeftButton, pos=tab._marker_center().toPoint())
        wait_for(lambda: term.hasFocus())
        assert term._owner_window.terminal is term
    assert not tab._has_attention


def test_early_idle_timeout_preserves_progress_and_pending_command(panels):
    worker, viewed, nav, _ = panels
    nav.select_window(viewed)
    tab = nav._edge_tab
    tab.stow(nav.screen(), 'right', nav.frameGeometry())
    term = worker.terminal
    changes = QSignalSpy(term.output_active_changed)
    finished = QSignalSpy(term.attention_requested)
    term._pending_user_command = True
    with patch('main_window.play_notify_sound'):
        for n in range(5):
            term._process_output_text(f'\rProcessed {n} items')
            assert tab._pulse_timer.isActive()
            # Deliver an obsolete timeout after the deadline has moved.
            term._activity_idle_timer.stop()
            term._activity_idle_timer.timeout.emit()
            assert term._activity_idle_timer.isActive()
            assert tab._pulse_timer.isActive()
            assert term._pending_user_command
            assert not finished
        wait_for(lambda: bool(finished))
    assert list(changes) == [[True], [False]]
    assert len(finished) == 1
    assert not tab._pulse_timer.isActive()
    assert tab._has_attention == 1


@pytest.mark.parametrize('edge', ['left', 'right', 'top', 'bottom'])
def test_stowed_handle_follows_delayed_display_migration(panels, edge):
    from PyQt6.QtCore import QObject, QRect, pyqtSignal

    class Display(QObject):
        availableGeometryChanged = pyqtSignal(QRect)
        geometryChanged = pyqtSignal(QRect)

        def __init__(self, area):
            super().__init__()
            self.area = area

        def availableGeometry(self):
            return self.area

        geometry = availableGeometry

    worker, viewed, nav, _ = panels
    nav.select_window(viewed)
    home = nav.screen()
    other = Display(QRect(-1800, -100, 1800, 1200))
    third = Display(QRect(2800, 0, 1600, 900))
    tab = nav._edge_tab
    tab.stow(home, edge, nav.frameGeometry())
    worker.terminal._process_output_text('progress')
    try:
        with patch.object(QApplication, 'screens', return_value=[home, other, third]), \
                patch.object(viewed, 'screen', return_value=home) as location:
            tab._screen_added(other)
            # The system moves the window after the screen-added notification.
            location.return_value = other
            wait_for(lambda: tab.docked_screen is other)
            assert other.geometry().contains(tab.geometry())
            assert other.geometry().contains(tab._reveal_position)
            assert tab.docked_edge == edge and not nav.isVisible()
            assert tab._pulse_timer.isActive()
            location.return_value = third
            tab.screen_removed(other)
            assert tab.docked_screen is third
            assert third.geometry().contains(tab.geometry())
            assert not nav.isVisible()
            # A deliberate drop on a separate screen must cancel pending retries.
            tab.stow(home, edge, nav.frameGeometry(), dropped=True)
            tab._screen_added(other)
            QTest.qWait(400)
            assert tab.docked_screen is home
    finally:
        tab.dismiss()


def test_display_positions_survive_migration_and_restart(panels):
    from PyQt6.QtCore import QObject, QRect, pyqtSignal

    class Display(QObject):
        availableGeometryChanged = pyqtSignal(QRect)
        geometryChanged = pyqtSignal(QRect)

        def __init__(self, name, area):
            super().__init__()
            self.label = name
            self.area = area

        def name(self):
            return self.label

        def geometry(self):
            return self.area

        availableGeometry = geometry

    _, _, panel, _ = panels
    tab = panel._edge_tab
    first = Display('studio', QRect(-1600, 0, 1600, 900))
    second = Display('gallery', QRect(0, 0, 1280, 800))
    config = {}
    with patch('app_config.update_config', side_effect=lambda data, **kw: config.update(data)), patch(
            'window_navigator.QCursor.pos', return_value=QPoint(400, 300)):
        try:
            tab._dock_handle(first, 'left', QPoint(-1600, 225))
            tab._dock_handle(second, 'bottom', QPoint(960, 799))
            assert len(config['navigator_display_positions']) == 2
            assert 'gallery' not in str(config)
            first.area = QRect(-2000, 0, 2000, 1200)
            tab._move_stowed_handle(first)
            assert tab.docked_edge == 'left' and abs(tab.geometry().center().y() - 300) <= 1
            panel.close()
            config['navigator_geometry'] = [40000, 40000, 320, 300]
            missing = dict(config)
            home_key = config['navigator_stowed_display']
            missing['navigator_display_positions'] = {home_key: config['navigator_display_positions'][home_key]}
            with patch('app_config.read_config', return_value=config), patch.object(
                    QApplication, 'screens', return_value=[second, first]):
                restored = WindowNavigatorPanel()
                try:
                    restored.show_floating(restore_position=True)
                    assert restored._edge_tab.docked_screen is first
                    assert restored._edge_tab.docked_edge == 'left'
                    restored._edge_tab._move_stowed_handle(second)
                    assert restored._edge_tab.docked_edge == 'bottom'
                    assert abs(restored._edge_tab.geometry().center().x() - 960) <= 1
                finally:
                    restored.close()
                    restored.deleteLater()
            with patch('app_config.read_config', return_value=missing), patch.object(
                    QApplication, 'screens', return_value=[second]) as screens:
                fallback = WindowNavigatorPanel()
                try:
                    with patch.object(fallback, 'screen', return_value=second):
                        fallback.show_floating(restore_position=True)
                    handle = fallback._edge_tab
                    assert handle.docked_screen is second and handle.docked_edge == 'left'
                    assert handle.display_config()['navigator_stowed_display'] == home_key
                    screens.return_value = [second, first]
                    handle._screen_added(first)
                    handle._settle_screen()
                    assert handle.docked_screen is first and handle.docked_edge == 'left'
                finally:
                    fallback.close()
                    fallback.deleteLater()
        finally:
            tab.dismiss()


def test_rebuilt_handle_retains_marker_click_and_hover(panels, activate_test_window):
    from PyQt6.QtWidgets import QWidget

    worker, viewed, panel, _ = panels
    if not panel.supports_screen_edge_hiding():
        pytest.skip("System-controlled placement")
    activate_test_window(viewed)
    panel.select_window(viewed)
    tab = panel._edge_tab
    terminal = worker.terminal
    with patch('window_navigator.QCursor.pos', return_value=panel.screen().availableGeometry().center()) as pointer:
        tab.stow(panel.screen(), 'right', panel.frameGeometry())
        with patch('main_window.play_notify_sound'):
            worker._request_nav_attention(terminal)
        assert tab._has_attention
        if QApplication.platformName() == 'cocoa':
            viewed._native_ns_window(tab).orderOut_(None)
        else:
            QWidget.setVisible(tab, False)
        tab._wait_for_input()
        tab._handle_recheck.stop()
        tab._check_handle_health()
        assert QTest.qWaitForWindowExposed(tab)
        assert tab._rebuilt_handle and tab.isVisible() and tab._has_attention
        QTest.mouseClick(tab, Qt.MouseButton.LeftButton, pos=tab._marker_center().toPoint())
        wait_for(lambda: terminal.hasFocus())
        assert not tab._has_attention
        pointer.return_value = tab.geometry().center()
        wait_for(panel.isVisible)
        assert not tab.isVisible()


def test_handle_drag_cancel_and_corner_tolerance(panels, activate_test_window):
    _, window, panel, _ = panels
    if not panel.supports_screen_edge_hiding():
        pytest.skip("System-controlled placement")
    activate_test_window(window)
    tab = panel._edge_tab
    screen = window.screen()
    area = screen.availableGeometry()
    with patch('window_navigator.QCursor.pos', return_value=area.center()), patch('app_config.update_config') as save:
        tab.stow(screen, 'left', panel.frameGeometry())
        original = tab.geometry()
        focus = QApplication.focusWindow()
        start = QPoint(12, 8)
        end = tab.mapFromGlobal(QPoint(area.right() - 2, area.center().y()))
        for reason in ('escape', 'inactive', 'wake', 'disconnect', 'ungrab'):
            QTest.mousePress(tab, Qt.MouseButton.LeftButton, pos=start)
            QTest.mouseMove(tab, end)
            preview = tab._handle_preview
            assert preview.isVisible() and preview.edge == 'right'
            assert preview.y() + start.y() == area.center().y()
            assert not preview.grab().isNull()
            if reason == 'escape':
                QTest.keyClick(window.terminal, Qt.Key.Key_Escape)
            elif reason == 'inactive':
                with patch.object(QApplication, 'applicationState', return_value=Qt.ApplicationState.ApplicationInactive):
                    QApplication.sendEvent(tab, QEvent(QEvent.Type.ApplicationStateChange))
            elif reason == 'wake':
                tab._resume_display()
            elif reason == 'disconnect':
                tab.screen_removed(object())
            else:
                QApplication.sendEvent(tab, QEvent(QEvent.Type.UngrabMouse))
            QTest.mouseRelease(tab, Qt.MouseButton.LeftButton, pos=end)
            assert not preview.isVisible() and tab._handle_press is None
            assert tab.geometry() == original and tab.isVisible()
            assert QApplication.focusWindow() is focus
        save.assert_not_called()
        QTest.mousePress(tab, Qt.MouseButton.LeftButton, pos=start)
        for dx, dy, edge in [(2, 25, 'right'), (11, 4, 'right'), (26, 2, 'top'), (4, 9, 'top')]:
            pos = tab.mapFromGlobal(area.topRight() + QPoint(-dx, dy))
            QTest.mouseMove(tab, pos)
            assert preview.edge == edge
        expected = preview.geometry()
        QTest.mouseRelease(tab, Qt.MouseButton.LeftButton, pos=pos)
        assert tab.geometry() == expected and tab.docked_edge == 'top'
        assert tab._highlight.isActive()
        assert QSignalSpy(tab._highlight.timeout).wait(1800)
        assert not tab._highlight.isActive()


def test_identical_displays_reconnect_and_cross_scale_drag(panels):
    from PyQt6.QtCore import QObject, QRect, pyqtSignal

    class Display(QObject):
        availableGeometryChanged = pyqtSignal(QRect)
        geometryChanged = pyqtSignal(QRect)

        def __init__(self, area, scale):
            super().__init__()
            self.area = area
            self.scale = scale

        def name(self):
            return 'Atlas'

        def devicePixelRatio(self):
            return self.scale

        def geometry(self):
            return self.area

        availableGeometry = geometry

    _, _, panel, _ = panels
    tab = panel._edge_tab
    left = Display(QRect(-1280, -80, 1280, 720), 2.)
    right = Display(QRect(0, 0, 1920, 1080), 1.)
    screens = [right, left]
    with patch.object(QApplication, 'screens', return_value=screens), patch(
            'app_config.update_config'), patch('window_navigator.QCursor.pos', return_value=QPoint(900, 300)):
        try:
            tab._dock_handle(right, 'bottom', QPoint(480, 1079))
            tab._dock_handle(left, 'left', QPoint(-1280, 280))
            left_id, right_id = tab._display_id(left), tab._display_id(right)
            assert left_id != right_id
            tab._grab_fraction = 10 / (tab.LENGTH - 1)
            with patch.object(QApplication, 'screenAt', return_value=right):
                display, edge, guide = tab._drag_target(QPoint(1750, 1079))
                assert display is right and edge == 'bottom'
                assert guide.left() == 1740 and guide.width() == tab.LENGTH
            screens.remove(left)
            tab.screen_removed(left)
            assert tab._display_id(right) == right_id
            assert tab.docked_screen is right and tab.docked_edge == 'bottom'
            assert tab.display_config()['navigator_stowed_display'] == left_id
            replacement = Display(QRect(-1600, 0, 1600, 900), 1.5)
            screens.append(replacement)
            tab._screen_added(replacement)
            tab._settle_screen()
            assert tab.docked_screen is replacement and tab.docked_edge == 'left'
            assert abs(tab.geometry().center().y() - 450) <= 1
            screens.remove(replacement)
            tab.screen_removed(replacement)
            tab._dock_handle(right, 'top', QPoint(960, 0))
            screens.append(replacement)
            tab._screen_added(replacement)
            tab._settle_screen()
            assert tab.docked_screen is right and tab.docked_edge == 'top'
        finally:
            tab.dismiss()


@pytest.mark.parametrize("edge", ["left", "right", "top", "bottom"])
def test_handle_enter_opens_immediately(panels, activate_test_window, edge):
    from PyQt6.QtCore import QPointF
    from PyQt6.QtGui import QEnterEvent

    _, viewed, panel, _ = panels
    if not panel.supports_screen_edge_hiding():
        pytest.skip("System-controlled placement")
    activate_test_window(viewed)
    tab = panel._edge_tab
    screen = viewed.screen()
    with patch('window_navigator.QCursor.pos', return_value=screen.availableGeometry().center()) as cursor:
        tab.stow(screen, edge, panel.frameGeometry())
        assert not panel.isVisible()
        cursor.return_value = tab.geometry().center()
        local = QPointF(tab.mapFromGlobal(cursor.return_value))
        QApplication.sendEvent(tab, QEnterEvent(local, local, QPointF(cursor.return_value)))
        assert panel.isVisible() and not tab.isVisible()


def test_hover_opens_immediately_and_tolerates_panel_boundary(panels, activate_test_window):
    _, viewed, panel, _ = panels
    activate_test_window(viewed)
    tab = panel._edge_tab
    screen = viewed.screen()
    area = screen.availableGeometry()
    with patch('window_navigator.QCursor.pos', return_value=area.center()) as cursor, patch(
            'window_navigator.time.monotonic', return_value=10.) as clock:
        tab.stow(screen, 'right', panel.frameGeometry())
        cursor.return_value = tab.geometry().center()
        tab._poll_edge()
        assert panel.isVisible()
        cursor.return_value = QPoint(panel.frameGeometry().left() - 12, panel.frameGeometry().center().y())
        tab.check_pointer()
        clock.return_value += .3
        tab.check_pointer()
        assert panel.isVisible()
        cursor.return_value = cursor.return_value - QPoint(30, 0)
        tab.check_pointer()
        clock.return_value += .15
        tab.check_pointer()
        assert not panel.isVisible()


def test_handle_recovers_when_release_is_swallowed(panels, activate_test_window):
    from PyQt6.QtCore import QObject

    class SwallowRelease(QObject):
        def eventFilter(self, obj, event):
            return event.type() == QEvent.Type.MouseButtonRelease

    _, window, panel, _ = panels
    if not panel.supports_screen_edge_hiding():
        pytest.skip("System-controlled placement")
    activate_test_window(window)
    tab = panel._edge_tab
    screen = window.screen()
    area = screen.availableGeometry()
    with patch('window_navigator.QCursor.pos', return_value=area.center()) as pointer:
        tab.stow(screen, 'left', panel.frameGeometry())
        original = tab.geometry()
        target = tab.mapFromGlobal(QPoint(area.right() - 2, area.center().y()))
        QTest.mousePress(tab, Qt.MouseButton.LeftButton, pos=tab.rect().center())
        QTest.mouseMove(tab, target)
        QTest.qWait(350)  # A pause with the button still held must keep the preview.
        assert tab._handle_preview.isVisible()
        swallow = SwallowRelease()
        tab.installEventFilter(swallow)
        QTest.mouseRelease(tab, Qt.MouseButton.LeftButton, pos=target)
        tab.removeEventFilter(swallow)
        QTest.qWait(400)
        assert not tab._handle_preview.isVisible() and tab._handle_press is None
        assert tab.geometry() == original and not panel.isVisible()
        pointer.return_value = original.center()
        wait_for(panel.isVisible)


def test_scrollback_badge_follows_pane_between_windows(panels):
    first, second, _, _ = panels
    with patch.object(first, '_start_split_process'):
        first._split_current_tab()
    moving = first.tab_terminals[0][-1]
    moving._scrollback_level = 2
    moving.scrollback_pressure_changed.emit(2)
    assert first._tab_badge_color(0) == '#e0524c'
    assert second._move_pane_next_to(first, moving, second.terminal, Qt.Orientation.Horizontal, False)
    assert first._tab_badge_color(0) is None
    assert second._tab_badge_color(0) == '#e0524c'
    moving._scrollback_level = 0
    moving.scrollback_pressure_changed.emit(0)
    assert second._tab_badge_color(0) is None
