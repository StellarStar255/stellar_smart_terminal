import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QFileDialog
from message_box import MessageBox as QMessageBox

from dialogs import DirectoryHistoryDialog


@pytest.fixture(scope="session")
def qt_app():
    # Keep one application alive when this is the first GUI test in the run.
    return QApplication.instance() or QApplication([])


def test_manage_filtered_paths(monkeypatch, qt_app):
    app = qt_app
    paths = ["/archive/east/maps", "/archive/notes", "/archive/west/maps"]
    dialog = DirectoryHistoryDialog(paths)
    dialog.show()
    dialog.activateWindow()
    app.processEvents()
    search = dialog.search_input
    rows = dialog.dir_list

    def visible_paths():
        return [rows.item(i).data(Qt.ItemDataRole.UserRole) for i in range(rows.count())
                if not rows.isRowHidden(i)]

    try:
        search.setFocus()
        search.setText("notes")
        assert visible_paths() == [paths[1]] and dialog.clear_search.isVisible()
        dialog.clear_search.trigger()
        assert visible_paths() == paths and not dialog.clear_search.isVisible()
        QTest.keyClicks(search, "MAPS arch")
        assert visible_paths() == [paths[0], paths[2]]
        QTest.keyClick(search, Qt.Key.Key_Return)
        assert dialog.isVisible() and rows.hasFocus()
        dialog.down_btn.click()
        assert dialog.get_directories() == [paths[2], paths[1], paths[0]]
        assert visible_paths() == [paths[2], paths[0]]
        assert not dialog.down_btn.isEnabled()

        search.setText("east maps")
        assert visible_paths() == [paths[0]]
        monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
        dialog.delete_btn.click()
        assert not visible_paths() and dialog.no_results.isVisible()
        assert not any(btn.isEnabled() for btn in (dialog.delete_btn, dialog.up_btn, dialog.down_btn))
        assert dialog.get_directories() == [paths[2], paths[1]]

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: "/archive/prints")
        dialog.add_btn.click()
        assert not search.text()
        assert visible_paths() == ["/archive/prints", paths[2], paths[1]]
        assert rows.currentRow() == 0
        assert not dialog.no_results.isVisible()
        assert paths == ["/archive/east/maps", "/archive/notes", "/archive/west/maps"]
    finally:
        dialog.close()
