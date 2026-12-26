# -*- coding: utf-8 -*-
"""批量传输的统一进度窗口：一次粘贴/上传只开一个窗口，每个条目占一行。

以前一次粘贴里每个条目（甚至每个 stat / download / upload 阶段）都弹一个
QProgressDialog —— 粘 25 个文件就是几十次弹框闪烁，既看不出整体进度，
出错了也说不清是哪一项。这里把一整批收敛成一个窗口：

    顶部：总说明 + 当前阶段（长路径中段省略，不会撑宽窗口）
    中间：总进度条（按「已完成条目 + 当前条目的完成比例」推进）
    下面：每个条目一行 —— 等待 / 进行中(带速率) / 已完成 / 失败(带原因)

窗口非模态：大批量传输期间应用照常可用。取消按钮只置位 + 发信号，
真正的中断动作（abort SSH 会话等）由调用方接信号处理。
"""
from typing import Optional
from weakref import finalize

from PyQt6 import sip
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QProgressBar, QPushButton,
    QTreeWidget, QTreeWidgetItem, QHeaderView, QSizePolicy, QAbstractItemView,
    QApplication, QProgressDialog,
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer
from PyQt6.QtGui import QPainter, QColor, QPalette

from i18n import t
from ssh_process_io import TransferCancellation

# 进度条刻度（千分比）：条目数少时也能按字节平滑推进
BAR_SCALE = 1000

STATE_PENDING = "pending"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_SKIPPED = "skipped"

_ROLE_ROW = Qt.ItemDataRole.UserRole


def _cancel_transfer_requests(requests):
    for request in requests:
        request.cancel()


class ProgressText:
    """A transfer label whose formatting arguments survive a language switch."""

    def __init__(self, key, *, prefix="", **values):
        self.key = key
        self.prefix = prefix
        self.values = values

    def __str__(self):
        return self.prefix + t(self.key, **self.values)


class FileProgressDialog(QProgressDialog):
    """Single transfer progress with a label that follows the interface language."""

    def __init__(self, label, maximum, parent, *, cancelable=True):
        self._label = label
        self._detail = ""
        self._cancelable = cancelable
        super().__init__(str(label), t("remote.cancel_transfer") if cancelable else None,
                         0, maximum, parent)
        self.setWindowTitle(t("remote.title"))

    def set_detail(self, detail):
        self._detail = detail
        self.setLabelText(f"{self._label} · {detail}" if detail else str(self._label))

    def apply_language(self):
        self.setWindowTitle(t("remote.title"))
        if self._cancelable:
            self.setCancelButtonText(t("remote.cancel_transfer"))
        self.set_detail(self._detail)


class ElidedLabel(QLabel):
    """中段省略的单行标签：长远端路径不会把窗口撑到屏幕外，也不会换行抖动。"""

    def __init__(self, text: str = "", parent=None, *, elide_mode=Qt.TextElideMode.ElideMiddle):
        super().__init__(text, parent)
        self._elide_mode = elide_mode
        self._full = text or ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,
                           QSizePolicy.Policy.Preferred)

    def setText(self, text: str):          # noqa: N802 — 覆盖 Qt 接口
        self._full = text or ""
        self.setToolTip(self._full)
        super().setText(self._full)
        self.update()

    def display_text(self):
        return self.fontMetrics().elidedText(self._full, self._elide_mode, self.contentsRect().width())

    def paintEvent(self, event):           # noqa: N802 — Qt 回调
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(self.contentsRect(),
                         int(self.alignment()) | int(Qt.TextFlag.TextSingleLine),
                         self.display_text())


class TransferProgressDialog(QDialog):
    """一批传输一个窗口。调用方按条目下标推进状态。

    典型用法（调用方在阻塞等待里反复调用）：
        dlg = TransferProgressDialog(names, parent=panel, header="正在粘贴到 …")
        dlg.canceled.connect(abort_everything)
        dlg.set_active_rows([0]); dlg.set_stage("正在下载 …")
        dlg.set_stage_progress(0.4, "4 MB / 10 MB · 1.2 MB/s")
        dlg.finish_row(0)                      # 或 finish_row(0, error="...")
        dlg.finish_all()                       # 全绿则自动关闭，有失败则留窗
    """

    # 第一次点「取消」：优雅停 —— 当前这个文件传完再停，别让远端留半截
    canceled = pyqtSignal()
    # 再点一次：不等了，立刻断（正在写的文件会不完整）
    force_canceled = pyqtSignal()
    # 用户手动收起 / 重新打开窗口（True = 现在可见）。调用方据此在面板上
    # 显示「传输进度」按钮，收起后还能找回来。
    visibility_changed = pyqtSignal(bool)
    progress_changed = pyqtSignal()

    def __init__(self, rows, parent=None, title: str = "", header: str = "",
                 delay_ms: int = 300):
        super().__init__(parent)
        self._base_title = title or ProgressText("transfer.title")
        self.setWindowTitle(str(self._base_title))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        # 传输窗口要一直看得见：非模态窗口很容易被别的窗口盖住再也找不到。
        # 嫌挡事就点「隐藏」，面板上的按钮能随时把它叫回来。
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        self.finished.connect(self.deleteLater)
        self._user_hidden = False
        self._auto_hidden = False   # 因模态框临时藏起来（非用户操作）

        self._names = list(rows)
        self._row_text = [ProgressText("transfer.state_pending")] * len(self._names)
        self._states = [STATE_PENDING] * len(self._names)
        self._errors: dict = {}
        self._active: list = []
        self._frac = 0.0
        self._canceled = False        # 优雅停（传完当前文件）
        self._force_canceled = False  # 强制停（立刻断）
        self._finished = False
        self._row_cancellations = None
        self._retry_failed = None
        self._can_cancel_running = True
        self._pause_requests = []
        self._paused = False
        self._user_skipped = set()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        self._header_text = header or ""
        self._stage_base = ""      # 当前阶段说明
        self._aggregate = ""       # 整批的字节/速率（多行同时在传时放这儿）
        self._header = ElidedLabel(str(self._header_text))
        layout.addWidget(self._header)

        self._stage = ElidedLabel("")
        stage_font = self._stage.font()
        stage_font.setPointSizeF(max(8.0, stage_font.pointSizeF() - 1))
        self._stage.setFont(stage_font)
        layout.addWidget(self._stage)

        self._bar = QProgressBar()
        self._bar.setRange(0, BAR_SCALE)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.valueChanged.connect(self.progress_changed)
        layout.addWidget(self._bar)

        self._tree = QTreeWidget()
        self._tree.setColumnCount(2)
        self._tree.setHeaderLabels([t("transfer.col_name"),
                                    t("transfer.col_status")])
        self._tree.setRootIsDecorated(False)
        # 长文件名多半只有中段不同（时间戳/哈希尾缀）——从中间省略才认得出
        self._tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self._tree.setUniformRowHeights(True)
        self._tree.setAlternatingRowColors(True)
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        header_view = self._tree.header()
        header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header_view.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self._tree.setColumnWidth(1, 220)
        for name in self._names:
            item = QTreeWidgetItem([name, t("transfer.state_pending")])
            item.setToolTip(0, name)
            self._tree.addTopLevelItem(item)
        layout.addWidget(self._tree, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self._cancel_row_button = QPushButton()
        self._cancel_row_button.hide()
        self._cancel_row_button.clicked.connect(self._cancel_selected)
        self._tree.itemSelectionChanged.connect(self._sync_row_actions)
        buttons.addWidget(self._cancel_row_button)
        self._pause_button = QPushButton()
        self._pause_button.hide()
        self._pause_button.clicked.connect(lambda: self.set_paused(not self._paused))
        buttons.addWidget(self._pause_button)
        self._retry_button = QPushButton()
        self._retry_button.hide()
        self._retry_button.clicked.connect(self._retry)
        buttons.addWidget(self._retry_button)
        # 「隐藏」只是收起窗口，传输照常继续；真正中断走「取消」
        self._hide_button = QPushButton(t("transfer.hide"))
        self._hide_button.clicked.connect(self.hide_for_now)
        buttons.addWidget(self._hide_button)
        self._button = QPushButton(t("transfer.cancel"))
        self._button.clicked.connect(self._on_button)
        buttons.addWidget(self._button)
        layout.addLayout(buttons)

        self.resize(620, min(520, 200 + 22 * min(len(self._names), 12)))
        self.apply_language()
        self._sync_summary()
        # 有模态框弹出来时自动让位（详见 _sync_with_modals）
        self._modal_watch = QTimer(self)
        self._modal_watch.setInterval(200)
        self._modal_watch.timeout.connect(self._sync_with_modals)
        self._modal_watch.start()
        # 秒完成的批次不该闪一下窗口：延时显示，期间完成就不再露面
        if delay_ms > 0:
            QTimer.singleShot(delay_ms, self._show_if_running)
        else:
            self._show_if_running()

    # ---------- 状态推进 ----------

    def enable_task_actions(self, retry_failed):
        self._row_cancellations = [TransferCancellation() for _ in self._states]
        self._retry_failed = retry_failed
        self._tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tree.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._tree.setCurrentItem(self._tree.topLevelItem(0))
        # Keep the callback outside the panel/dialog cycle so GC can call it safely.
        # Qt can also destroy the dialog while callers still hold its wrapper.
        cancel_requests = finalize(self, _cancel_transfer_requests, self._row_cancellations)
        cancel_requests.atexit = False
        self.destroyed.connect(cancel_requests)
        self._sync_row_actions()

    def enable_local_pause(self, preparation):
        self._pause_requests = [preparation, *self._row_cancellations]
        self._pause_button.show()
        self.force_canceled.connect(self.cancel_local_tasks)
        self.destroyed.connect(preparation.cancel)

    def cancel_local_tasks(self):
        if self._pause_requests:
            _cancel_transfer_requests(self._pause_requests)
            self.set_paused(False)

    def set_paused(self, paused):
        self._paused = paused and not (self._finished or self._canceled)
        for request in self._pause_requests:
            request.set_paused(self._paused)
        self._pause_button.setText(t('transfer.resume' if self._paused else 'transfer.pause'))
        self._pause_button.setEnabled(not self._canceled)
        self._refresh_stage()

    def result_summary(self):
        skipped = self._states.count(STATE_SKIPPED)
        return t('transfer.result', done=self._states.count(STATE_DONE),
                 skipped=len(self._user_skipped), canceled=skipped - len(self._user_skipped),
                 failed=len(self._errors))

    def has_task_actions(self):
        return self._row_cancellations is not None

    def task_cancellation(self, index):
        if self._row_cancellations is not None:
            return self._row_cancellations[index]
        return None

    def allow_cancel_running(self, allowed):
        self._can_cancel_running = allowed
        self._sync_row_actions()

    def _selected_row(self):
        return self._tree.indexOfTopLevelItem(self._tree.currentItem())

    def _sync_row_actions(self):
        if not self.has_task_actions():
            return
        index = self._selected_row()
        self._cancel_row_button.setVisible(not self._finished)
        self._cancel_row_button.setEnabled(
            not self._canceled and index >= 0 and self._states[index] in (STATE_PENDING, STATE_RUNNING)
            and (self._can_cancel_running or self._states[index] == STATE_PENDING)
            and not self.task_cancellation(index).cancelled())
        self._retry_button.setVisible(self._finished and bool(self._errors))

    def _cancel_selected(self):
        index = self._selected_row()
        if self._cancel_row_button.isEnabled() and index >= 0:
            self.task_cancellation(index).cancel()
            self._set_status_text(index, ProgressText('transfer.canceling'))
            self._sync_row_actions()

    def _retry(self):
        if self._finished and self._errors and self._retry_failed is not None:
            retry = self._retry_failed
            failed = sorted(self._errors)
            self.hide()
            accepted = retry(failed)
            if not sip.isdeleted(self):
                if accepted is False:
                    self.show()
                else:
                    self.close()

    def finish_cancelled_row(self, index):
        self._states[index] = STATE_SKIPPED
        self._errors.pop(index, None)
        self._active = [row for row in self._active if row != index]
        self._set_status_text(index, ProgressText('transfer.state_skipped'))
        self._sync_summary()

    def set_header(self, text: str):
        self._header_text = text or ""
        self._header.setText(str(self._header_text))
        self._refresh_stage()

    def set_stage(self, text, detail=""):
        """当前阶段说明（"正在下载 /a/b…"）。"""
        self._stage_base = text or ""
        self._aggregate = detail
        self._refresh_stage()

    def set_active_rows(self, indices, detail: str = ""):
        """把这些条目标记为进行中，并把「当前批完成比例」清零。"""
        self._active = [i for i in indices if 0 <= i < len(self._states)]
        self._frac = 0.0
        for i in self._active:
            if self._states[i] == STATE_PENDING:
                self._states[i] = STATE_RUNNING
            request = self.task_cancellation(i)
            if request is None or not request.cancelled():
                self._set_status_text(i, detail or ProgressText("transfer.state_running"))
        self._sync_summary()

    def requeue_row(self, index: int):
        """把一行退回「等待中」。

        本地文件是攒成一批最后统一传的：扫到它时为它做了准备工作（解冲突、
        覆盖前删旧文件）所以标了「进行中」，但准备完就是排队等着，并没有在
        传数据——继续显示「进行中」是骗人的。
        """
        if not (0 <= index < len(self._states)):
            return
        if self._states[index] != STATE_RUNNING:
            return
        self._states[index] = STATE_PENDING
        self._set_status_text(index, ProgressText("transfer.state_pending"))
        self._active = [i for i in self._active if i != index]
        self._frac = 0.0
        self._sync_summary()

    def set_row_detail(self, index: int, text: str):
        """给某一行单独写状态文案（只对进行中的行生效）。"""
        if 0 <= index < len(self._states) and self._states[index] == STATE_RUNNING:
            self._set_status_text(index, text)

    def set_stage_progress(self, fraction: float, detail: str = ""):
        """当前活动条目的完成比例 0..1；detail 为速率/字节等短文案。

        detail 只有在「正好一行在传」时才写进那一行——它描述的是那一个
        条目。多行同时在传（如一条 tar 流里的一整批）时这个数字是整批的
        总量，写进每一行就成了 64 行一模一样的 "129 MB / 162.8 MB"；
        这种情况下它归到阶段行，行上只写「进行中…」。
        """
        self._frac = min(1.0, max(0.0, float(fraction)))
        if detail:
            running = [i for i in self._active
                       if self._states[i] == STATE_RUNNING]
            if len(running) == 1:
                self._set_status_text(running[0], detail)
                self._aggregate = ""
            else:
                self._aggregate = detail
            self._refresh_stage()
        self._sync_summary()

    def finish_row(self, index: int, error: Optional[str] = None,
                   force: bool = False):
        """标记一行成败。

        force：允许改写已经落定的行 —— 传输中按字节推进的「已完成」是乐观
        标记，整批失败时必须能被纠正回来，否则就会出现「63 个 Done 但其实
        一个都没传上去」。
        """
        if not (0 <= index < len(self._states)):
            return
        if (not force
                and self._states[index] in (STATE_DONE, STATE_FAILED,
                                            STATE_SKIPPED)):
            return
        if force and index in self._errors and not error:
            return          # 不许把已经确认的失败改回成功
        if error:
            self._states[index] = STATE_FAILED
            self._errors[index] = error
            self._set_status_text(index, ProgressText("transfer.state_failed", error=error))
            item = self._tree.topLevelItem(index)
            if item is not None:
                color = self._error_color()
                item.setForeground(0, color)
                item.setForeground(1, color)
                item.setToolTip(1, error)
        else:
            self._states[index] = STATE_DONE
            self._set_status_text(index, ProgressText("transfer.state_done"))
        if index in self._active:
            self._active = [i for i in self._active if i != index]
            self._frac = 0.0
        self._sync_summary()

    def skip_row(self, index: int):
        """用户在冲突框里选了「跳过」：该行既不算完成也不算失败，记「已跳过」。

        与 finish_all 里给没做成的条目补的「已取消」同一状态值、不同文案：
        前者是用户主动的选择，后者是中途取消/中断的兜底。
        """
        if not (0 <= index < len(self._states)):
            return
        if self._states[index] in (STATE_DONE, STATE_FAILED, STATE_SKIPPED):
            return
        self._states[index] = STATE_SKIPPED
        self._user_skipped.add(index)
        self._set_status_text(index, ProgressText("transfer.state_skipped_user"))
        if index in self._active:
            self._active = [i for i in self._active if i != index]
            self._frac = 0.0
        self._sync_summary()

    def finish_rows(self, indices, error_by_index: Optional[dict] = None):
        for i in indices:
            self.finish_row(i, (error_by_index or {}).get(i))

    # ---------- 收起 / 找回 ----------

    def hide_for_now(self):
        """收起窗口，传输继续跑（面板上的按钮可以把它叫回来）。"""
        if self._finished:
            self.close()
            return
        self._user_hidden = True
        self.hide()
        self.visibility_changed.emit(False)

    def yield_for_modal(self):
        """有模态框要弹了：先把自己藏起来，别压在人家上面。

        为什么是「藏」而不是「临时去掉置顶」：改 window flag 会销毁并重建
        原生窗口，在模态状态下做这件事会直接段错误（CI 上 macOS 与 Linux
        各崩过一次）。hide/show 不碰窗口句柄，安全且效果一样明确。
        """
        if self._finished or self._user_hidden or not self.isVisible():
            return
        self._auto_hidden = True
        self.hide()

    def restore_after_modal(self):
        """模态框关掉了：把刚才自动藏起来的窗口放回来（用户手动收起的不动）。"""
        if not self._auto_hidden:
            return
        self._auto_hidden = False
        if self._finished or self._user_hidden:
            return
        self.show()
        self.raise_()

    def _sync_with_modals(self):
        """定时检查：应用里有模态框就让位，没有就回来。

        用 activeModalWidget（Qt 自己维护的状态）而不是 WindowBlocked /
        WindowUnblocked 事件 —— 那两个事件在 offscreen 平台压根不发，等于
        没法自动化验证。
        """
        if self._finished:
            return
        if QApplication.activeModalWidget() is not None:
            self.yield_for_modal()
        else:
            self.restore_after_modal()

    def reopen(self):
        """把收起的窗口叫回来并顶到最前。"""
        self._user_hidden = False
        self.show()
        self.raise_()
        self.activateWindow()
        self.visibility_changed.emit(True)

    def finish_all(self):
        """收尾：没失败就自动关窗；有失败则留窗（收起过也叫回来），按钮变「关闭」。"""
        self._finished = True
        self._pause_button.hide()
        # 收尾时还挂在 pending/running 上的都是没做成的（取消/中途 break）——
        # 一律记「已取消」，绝不把没验证过的条目标成已完成
        for i, state in enumerate(self._states):
            if state in (STATE_PENDING, STATE_RUNNING):
                self._states[i] = STATE_SKIPPED
                self._set_status_text(i, ProgressText("transfer.state_skipped"))
        self._active = []
        self._frac = 0.0
        self._modal_watch.stop()
        self._sync_summary()
        if not self.failures():
            # 不发 visibility_changed：那个信号的含义是「用户收起了，
            # 面板上亮个按钮好找回来」，任务都结束了没什么可找回的
            self.close()
            return
        self._bar.setValue(BAR_SCALE)
        self._stage_base = ""
        self._aggregate = ""
        self._refresh_stage()
        self._hide_button.hide()
        self._button.setEnabled(True)
        self._refresh_button()
        # 有失败必须让人看见，哪怕之前被收起来了
        self.show()
        self.raise_()

    # ---------- 查询 ----------

    def was_canceled(self) -> bool:
        """用户是否点过取消（含优雅停）——调用方据此不再启动新的传输。"""
        return self._canceled

    def was_force_canceled(self) -> bool:
        """是否已经强制中断（可以关 socket 了）。"""
        return self._force_canceled

    def is_finished(self) -> bool:
        return self._finished

    def failures(self) -> dict:
        """{条目下标: 错误文案}"""
        return dict(self._errors)

    def row_states(self) -> list:
        return list(self._states)

    def stage_text(self) -> str:
        return self._stage.text()

    def row_status_text(self, index: int) -> str:
        item = self._tree.topLevelItem(index)
        return item.text(1) if item is not None else ""

    def overall_value(self) -> int:
        return self._bar.value()

    # ---------- 内部 ----------

    def apply_language(self):
        self._tree.setHeaderLabels([t("transfer.col_name"), t("transfer.col_status")])
        for index, label in enumerate(self._row_text):
            if isinstance(label, ProgressText):
                self._tree.topLevelItem(index).setText(1, str(label))
        self._header.setText(str(self._header_text))
        self._hide_button.setText(t("transfer.hide"))
        self._cancel_row_button.setText(t('transfer.cancel_item'))
        self._pause_button.setText(t('transfer.resume' if self._paused else 'transfer.pause'))
        self._retry_button.setText(t('transfer.retry_failed'))
        self._refresh_button()
        self._refresh_stage()
        self._sync_summary()

    def _refresh_button(self):
        if self._finished:
            key = "transfer.close"
        elif self._force_canceled:
            key = "transfer.canceling"
        elif self._canceled:
            key = "transfer.canceling" if self.has_task_actions() else "transfer.force_stop"
        else:
            key = "transfer.cancel"
        self._button.setText(t(key))
        self._button.setToolTip(t("transfer.force_stop_tip") if key == "transfer.force_stop" else "")

    def _show_if_running(self):
        # 用户已经手动收起过就别再自作主张弹出来
        if not self._finished and not self._user_hidden:
            self.show()

    def _refresh_stage(self):
        """阶段行 = 阶段说明 + 整批统计；与顶部那句完全相同就不重复占一行。"""
        # 请求过停止就一直显示「正在收尾」，别被后续阶段文案盖掉
        if self._canceled and not self._finished:
            self._stage.setText(t("transfer.finishing_current"))
            return
        if self._finished and self._pause_requests:
            self._stage.setText(self.result_summary())
            return
        if self._paused:
            self._stage.setText(t("transfer.paused"))
            return
        base = str(self._stage_base)
        if base and base == str(self._header_text):
            base = ""
        self._stage.setText(" · ".join(str(part) for part in (base, self._aggregate) if part))

    def _set_status_text(self, index: int, text: str):
        item = self._tree.topLevelItem(index)
        if item is not None:
            self._row_text[index] = text
            item.setText(1, str(text))

    def _error_color(self) -> QColor:
        """深/浅底各自可读的红（不写死 QSS，跟随当前调色板）。"""
        window = self.palette().color(QPalette.ColorRole.Window)
        return QColor("#ff7b72") if window.lightness() < 128 else QColor("#c0392b")

    def _settled_count(self) -> int:
        return len(self._states) - self._states.count(STATE_PENDING) - self._states.count(STATE_RUNNING)

    def _sync_summary(self):
        total = len(self._states) or 1
        settled = self._settled_count()
        running = sum(1 for i in self._active
                      if self._states[i] == STATE_RUNNING)
        value = (settled + running * self._frac) / total
        self._bar.setValue(int(min(1.0, max(0.0, value)) * BAR_SCALE))
        failed = len(self._errors)
        if self._finished and self._pause_requests:
            summary = self.result_summary()
        elif failed:
            summary = t("transfer.summary_failed", done=settled,
                        total=len(self._states), failed=failed)
        else:
            summary = t("transfer.summary_ok", done=settled,
                        total=len(self._states))
        self.setWindowTitle(f"{self._base_title} · {summary}")
        self._sync_row_actions()

    def _on_button(self):
        if self._finished:
            self.close()
            return
        if self._canceled:
            if not self.has_task_actions():
                self._request_force_cancel()
        else:
            self._request_cancel()

    def _request_cancel(self):
        """第一次「取消」：优雅停——把正在传的这个文件传完再停。

        直接关 socket 会让远端那个文件留半截（用户明确要求别这样）。
        真的等不及可以再按一次按钮强制中断。
        """
        if self._canceled:
            return
        self._canceled = True
        if self._pause_requests:
            self._pause_requests[0].cancel()
            if self._paused:
                self.cancel_local_tasks()
            self.set_paused(False)
        if self.has_task_actions():
            self._button.setEnabled(False)
            self._sync_row_actions()
        self._refresh_button()
        self._refresh_stage()
        self.canceled.emit()

    def _request_force_cancel(self):
        """再按一次：立刻中断，正在写的那个文件会不完整。"""
        if self._force_canceled:
            return
        self._force_canceled = True
        self._button.setEnabled(False)
        self._refresh_button()
        self.force_canceled.emit()

    # Esc / 关窗 = 收起（传输继续），不是取消 —— 取消是「取消」按钮的事，
    # 关个窗就把几十个文件的传输掐了太吓人。收尾之后照常关闭。
    def reject(self):                      # noqa: N802 — Qt 接口
        if not self._finished:
            self.hide_for_now()
            return
        super().reject()

    def closeEvent(self, event):           # noqa: N802 — Qt 回调
        if not self._finished:
            self.hide_for_now()
            event.ignore()
            return
        super().closeEvent(event)
