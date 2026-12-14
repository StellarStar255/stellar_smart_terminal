"""Nonblocking Markdown export with optional approval of the rendered PDF."""
from dataclasses import asdict
import json
from pathlib import Path
import sys

from PyQt6.QtCore import QBuffer, QIODevice, QProcess, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QMessageBox, QProgressDialog, QVBoxLayout

from file_persistence import atomic_writer
from i18n import get_language, t


def preview_pdf(parent, data):
    from PyQt6.QtPdf import QPdfDocument
    from PyQt6.QtPdfWidgets import QPdfView

    dialog = QDialog(parent)
    dialog.setWindowTitle(t('editor.print_preview'))
    layout = QVBoxLayout(dialog)
    view = QPdfView(dialog)
    pdf = QPdfDocument(view)
    buffer = QBuffer(pdf)
    buffer.setData(data)
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    pdf.load(buffer)
    if pdf.status() != QPdfDocument.Status.Ready:
        pdf.close()
        dialog.deleteLater()
        raise ValueError(t('editor.export_failed'))
    view.setDocument(pdf)
    view.setPageMode(QPdfView.PageMode.MultiPage)
    view.setZoomMode(QPdfView.ZoomMode.FitInView)
    layout.addWidget(view)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.resize(850, 760)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        pdf.close()
        dialog.deleteLater()


def stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class ExportProgress(QProgressDialog):
    def __init__(self, parent, path, pdf, options):
        super().__init__(path.name, t('shortcuts.cancel'), 0, 100, parent)
        self.setWindowTitle(t('editor.export_pdf' if pdf else 'editor.export_html'))
        self.path = path
        self.preview = pdf and options.preview
        self.before = stamp(path)
        self.expected = None
        self.stopped = False
        self.process = QProcess(self)
        self.process.started.connect(self.check_cancel)
        self.process.readyReadStandardOutput.connect(self.read_progress)
        self.process.finished.connect(self.finished_render)
        self.process.errorOccurred.connect(self.failed_start)
        self.canceled.connect(self.cancel_render)
        self.setMinimumDuration(0)
        self.setValue(0)

    def start(self, pane, pdf, options):
        request = json.dumps(dict(
            source=str(pane._current_file), text=pane.export_text(), size=pane._editor_point_size,
            font=pane.font().toString(), families=pane.code_font().families(),
            language=get_language(), target=str(self.path), pdf=pdf, options=asdict(options)),
            ensure_ascii=False).encode()
        args = [] if getattr(sys, 'frozen', False) else [str(Path(__file__).with_name('app.py'))]
        self.process.start(sys.executable, [*args, '--render-markdown'])
        self.process.write(request)
        self.process.closeWriteChannel()

    def check_cancel(self):
        if self.stopped:
            self.process.kill()

    def cancel_render(self):
        self.stopped = True
        if self.process.state() == QProcess.ProcessState.NotRunning:
            self.deleteLater()
        else:
            self.process.kill()

    def failed_start(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.finish(None)

    def read_progress(self):
        while self.expected is None and self.process.canReadLine():
            line = bytes(self.process.readLine()).strip()
            tag, _, number = line.partition(b' ')
            if not number.isdigit():
                continue
            if tag == b'PROGRESS' and not self.stopped and not self.wasCanceled():
                self.setValue(int(number))
            elif tag == b'DATA':
                self.expected = int(number)

    def finished_render(self, code, status):
        self.read_progress()
        data = bytes(self.process.readAllStandardOutput())
        ok = code == 0 and status == QProcess.ExitStatus.NormalExit and len(data) == self.expected
        self.finish(data if ok else None)

    def finish(self, data):
        self.hide()
        parent = self.parentWidget()
        try:
            if self.stopped or self.wasCanceled():
                return
            if not data:
                raise ValueError(t('editor.export_failed'))
            if self.preview and not preview_pdf(parent, data):
                return
            if self.stopped or self.wasCanceled():
                return
            if stamp(self.path) != self.before:
                raise ValueError(t('editor.save_conflict_title'))
            with atomic_writer(self.path, binary=True) as stream:
                stream.write(data)
            box = QMessageBox(parent)
            box.setText(str(self.path))
            box.setIcon(QMessageBox.Icon.Information)
            box.setStandardButtons(QMessageBox.StandardButton.Close)
            for label, target in [('explorer.open', self.path), ('editor.folder', self.path.parent)]:
                action = box.addButton(t(label), QMessageBox.ButtonRole.ActionRole)
                action.clicked.connect(lambda _, p=target: QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
            box.finished.connect(box.deleteLater)
            box.show()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(parent, t('editor.export_failed'), str(exc))
        finally:
            self.deleteLater()


def start_export(pane, parent, path, pdf, options):
    path = Path(path)
    try:
        if path.resolve() == Path(pane._current_file).resolve():
            raise ValueError(t('editor.export_failed'))
        dialog = ExportProgress(parent, path, pdf, options)
        dialog.start(pane, pdf, options)
        return dialog
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, t('editor.export_failed'), str(exc))
