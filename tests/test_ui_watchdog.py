import logging
import threading
import time

from ui_watchdog import UiWatchdog


def test_blocked_thread_sampled_once_without_locals(caplog):
    private_text = "orchid-pond-secret"
    probe = UiWatchdog.__new__(UiWatchdog)
    probe.sample = (time.monotonic() - 4, 2, 5, 1200)
    probe.thread_id = threading.get_ident()
    probe.stop = threading.Event()
    with caplog.at_level(logging.INFO, logger='ui_watchdog'):
        worker = threading.Thread(target=probe.monitor)
        worker.start()
        try:
            time.sleep(1.25)
        finally:
            probe.stop.set()
            worker.join()
    assert caplog.text.count("windows=2 panes=5") == 1
    assert "test_blocked_thread_sampled_once" in caplog.text
    assert private_text not in caplog.text


def test_read_rotated_log_only_diagnostic_fields(tmp_path):
    from ui_watchdog import read_events
    path = tmp_path / 'garden.log'
    prefix = '2026-01-02 10:00:00,123 INFO ui_watchdog: UI heartbeat '
    key = 'a' * 32
    (tmp_path / 'garden.log.1').write_text(
        prefix + f'gap 3.25s windows=3 panes=9 prior_output_Bps=540 id={key} stack=garden.py:3:pick\n',
        encoding='utf-8')
    path.write_text('other terminal text\n' + prefix + f'resumed id={key} gap=4.50s\n' +
                    prefix + 'gap 3.12s windows=1 panes=2 prior_output_Bps=71 stack=tree.py:8:grow\n',
                    encoding='utf-8')
    rows = read_events(path)
    assert len(rows) == 2
    assert rows[0][1] == '≥ 3.12 s'
    assert rows[1][1:] == ('4.50 s', '3', '9', '540', 'garden.py:3:pick')
