import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtCore import QEvent
from PyQt6.QtWidgets import QApplication, QMenu
from main_window import MainWindow
from recent_commands import recent_local_presets, remember_local_command


class RecentLocalCommandTests(unittest.TestCase):
    def test_recent_order_and_limit_survive_a_fresh_process(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            presets = [{'name': str(i), 'commands': ['echo ' + str(i)]} for i in range(23)]
            for preset in [presets[22], *presets, presets[5], presets[22], presets[21]]:
                remember_local_command(folder, preset['name'], preset['commands'])
            code = (
                "import json, sys; from recent_commands import recent_local_presets; "
                "print(json.dumps([p['name'] for p in recent_local_presets(sys.argv[1], json.load(sys.stdin))]))"
            )
            output = subprocess.check_output(
                [sys.executable, '-c', code, folder], input=json.dumps(presets), text=True,
                cwd=Path(__file__).resolve().parents[1])
            expected = [22, 5, 21] + [i for i in range(18) if i != 5]
            self.assertEqual(json.loads(output), [str(i) for i in expected])

    def test_old_history_starts_each_used_preset_at_one(self):
        from app_config import update_config_with
        from recent_commands import _preset_key

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, STELLAR_DATA_DIR=folder):
            a, b = [{'name': name, 'commands': [name]} for name in ('A', 'B')]
            keys = [_preset_key(p['name'], p['commands']) for p in (b, a)]
            history = {os.path.normcase(os.path.realpath(folder)): keys}
            update_config_with(lambda config: config.update(recent_local_commands=history))
            self.assertEqual(recent_local_presets(folder, [a, b]), [a, b])
            remember_local_command(folder, b['name'], b['commands'])
            self.assertEqual(recent_local_presets(folder, [a, b]), [b, a])

    def test_only_delivered_local_presets_in_current_directory(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, STELLAR_DATA_DIR=directory):
            window = MainWindow()
            try:
                terminal = window.terminal
                menu = QMenu(terminal)
                a, b = [{'name': name, 'commands': ['echo first', 'echo ' + name]} for name in ('A', 'B')]
                window.local_presets = [a, b]
                window.presets = [a]
                window._window_cwd = directory

                def run(preset, cwd):
                    window._quick_command_entry(terminal, preset, cwd, '', lambda: True).run()

                with patch.object(terminal, 'is_running', return_value=True), \
                     patch.object(terminal, '_write_to_backend', return_value=True) as write:
                    run(a, None)
                    terminal.send_text('echo manual\r')
                    with patch('main_window.confirm_preset_run', return_value=False):
                        run(a, directory)
                    write.side_effect = [True, False]
                    run(a, directory)
                    self.assertEqual(recent_local_presets(directory, [a, b]), [])
                    write.side_effect = None
                    run(a, directory)
                    run(b, directory)
                    terminal._populate_recent_commands(menu)
                    self.assertEqual([item.text() for item in menu.actions()], ['A', 'B'])
                    menu.actions()[1].trigger()
                    self.assertEqual(recent_local_presets(directory, [a, b]), [b, a])
                    run(a, directory)
                    self.assertEqual(recent_local_presets(directory, [a, b]), [a, b])
                    window._window_cwd = os.path.join(directory, 'other')
                    terminal._populate_recent_commands(menu)
                    self.assertFalse(menu.actions()[0].isEnabled())
                    self.assertEqual(recent_local_presets(directory, [b]), [b])
            finally:
                window._force_closing = True
                window.close()
                window.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                app.processEvents()
