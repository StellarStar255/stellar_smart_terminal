"""Nonblocking Markdown export with optional approval of the rendered PDF."""
from dataclasses import asdict
import json
from pathlib import Path
import sys

from PyQt6.QtCore import QProcess, QUrl, QSize, Qt
from PyQt6.QtGui import QDesktopServices, QImage, QPainter
from PyQt6.QtWidgets import QAbstractScrollArea, QDialog, QDialogButtonBox, QProgressDialog, QVBoxLayout
from message_box import MessageBox as QMessageBox

from file_persistence import atomic_writer
from i18n import get_language, t


def render_page(pdf, index, size):
    """Copy the bitmap before releasing the PDFium page and its buffers."""
    page = pdf[index]
    try:
        width, height = page.get_size()
        scale = min(size.width() / width, size.height() / height)
        bitmap = page.render(scale=scale, rev_byteorder=True, prefer_bgrx=True)
        try:
            return QImage(bytes(bitmap.buffer), bitmap.width, bitmap.height, bitmap.stride,
                          QImage.Format.Format_RGBX8888).copy()
        finally:
            bitmap.close()
    finally:
        page.close()


class PrintPreview(QAbstractScrollArea):
    """The export uses the same paper size throughout. Cache only visible pages."""
    def __init__(self, pdf, parent):
        super().__init__(parent)
        self.pdf = pdf
        self.pages = {}
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.pages.clear()
        height = self.viewport().height()
        bar = self.verticalScrollBar()
        position = bar.value() / max(1, bar.pageStep())
        bar.setPageStep(height)
        bar.setRange(0, (len(self.pdf) - 1) * height)
        bar.setValue(round(position * height))

    def paintEvent(self, event):
        viewport = self.viewport()
        step = max(1, viewport.height())
        first, offset = divmod(self.verticalScrollBar().value(), step)
        ratio = viewport.devicePixelRatioF()
        size = (viewport.size() - QSize(16, 16)).expandedTo(QSize(1, 1)) * ratio
        painter = QPainter(viewport)
        try:
            painter.fillRect(viewport.rect(), Qt.GlobalColor.darkGray)
            visible = {}
            for index in range(first, min(first + 1 + bool(offset), len(self.pdf))):
                image = self.pages.get(index)
                if image is None:
                    image = render_page(self.pdf, index, size)
                    image.setDevicePixelRatio(ratio)
                visible[index] = image
                x = (viewport.width() - image.width() / ratio) / 2
                y = (step - image.height() / ratio) / 2 + (index - first) * step - offset
                painter.drawImage(round(x), round(y), image)
            self.pages = visible
        except Exception as exc:
            # Never let a native rendering error escape a Qt paint callback.
            self.parentWidget().setProperty('renderError', str(exc) or t('editor.export_failed'))
            self.parentWidget().reject()
        finally:
            painter.end()


def preview_pdf(parent, data):
    import pypdfium2 as pdfium
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise ValueError(t('editor.export_failed')) from exc
    with pdf:
        if not len(pdf):
            raise ValueError(t('editor.export_failed'))
        dialog = QDialog(parent)
        dialog.setWindowTitle(t('editor.print_preview'))
        layout = QVBoxLayout(dialog)
        view = PrintPreview(pdf, dialog)
        layout.addWidget(view)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(850, 760)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            if dialog.property('renderError'):
                raise ValueError(dialog.property('renderError'))
            return accepted
        finally:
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
            box.setWindowTitle(t("history.export_success_title"))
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
