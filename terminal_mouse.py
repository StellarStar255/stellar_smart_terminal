"""终端鼠标与选区层 mixin（从 terminal_widget.py 拆出，行为不变）

TerminalWidget 的鼠标事件/选区/文本提取/URL/拖放方法集合，纯方法搬迁：
- mousePressEvent / mouseMoveEvent / mouseReleaseEvent / contextMenuEvent /
  dragEnterEvent / dropEvent：事件入口；_send_mouse_event / _send_wheel_to_app
  把鼠标转发给开启了鼠标上报的应用（vim/tmux 等）
- _pos_to_cell / _pos_to_absolute_cell / _absolute_to_display_row：像素↔格坐标
- _select_word_at / _select_line_at / _get_line_text / _is_row_soft_wrapped /
  _local_wrap_width / _row_fills_to_edge：双击选词/三击选行与折行判定
  （@_history_gesture 让一次手势只拍一次历史快照）
- _get_selection_range / _get_selected_text(_locked) / _get_all_content(_locked) /
  _copy_selection_to_clipboard / _select_all / _clear_selection：选区与复制
- _get_url_at_pos / _open_url / _move_cursor_to_click / _auto_scroll_tick

状态（selection_start/end、_auto_scroll_timer 等）仍由 TerminalWidget.__init__
初始化并持有；本 mixin 不可独立实例化。
"""

import unicodedata
import functools
import math
import os
import re
import sys
import time
from collections import Counter
from difflib import SequenceMatcher

from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QSize, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import (
    QAction, QActionEvent, QActionGroup, QColor, QCursor, QPainter, QDesktopServices,
    QDragEnterEvent, QDropEvent, QKeySequence, QMouseEvent
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMenu, QMessageBox, QPushButton, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTabWidget,
    QToolButton, QWidget, QWidgetAction,
)
from command_palette import Command, CommandSearchEdit, matching_commands
from recent_commands import (
    clear_project_commands, forget_local_command, frequent_presets, has_command_history,
    latest_removal, menu_state, move_pin, pin_command, project_presets, remember_removal,
    restore_command, save_page, saved_page,
)
from app_config import get_config_path, read_config
from dialogs import confirm_preset_run
from i18n import t
from local_command_categories import category_name
from widgets import suppress_popup_flash


class _TerminalPopupMenu(QMenu):
    def __init__(self, *args):
        super().__init__(*args)
        suppress_popup_flash(self)
        # The corner pixels must let the window beneath the popup show through.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet("""
            QMenu {
                background-color: #2d2d44;
                color: #eaeaea;
                border: 1px solid #3d3d5c;
                border-radius: 10px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 20px 6px 4px;
                border-radius: 3px;
            }
            QMenu::item:selected {
                background-color: #667eea;
            }
            QMenu::item:disabled {
                color: #666;
            }
        """)


class _TerminalContextMenu(_TerminalPopupMenu):
    """Keep cascading menus responsive while a child popup owns mouse events."""
    def __init__(self, parent):
        super().__init__(parent)
        self._hover_timer = QTimer(self, interval=80)
        self._hover_timer.timeout.connect(self._follow_pointer)

    def showEvent(self, event):
        super().showEvent(event)
        self._last_pointer = QCursor.pos()
        self._hover_timer.start()

    def hideEvent(self, event):
        self._hover_timer.stop()
        super().hideEvent(event)

    def _follow_pointer(self):
        pointer = QCursor.pos()
        if pointer == self._last_pointer:
            return
        self._last_pointer = pointer
        point = self.mapFromGlobal(pointer)
        if not self.rect().contains(point):
            return
        popup = QApplication.activePopupWidget()
        while popup is not self:
            if not isinstance(popup, QMenu) or popup.frameGeometry().contains(pointer):
                return
            popup = popup.parentWidget()
        action = self.actionAt(point)
        if action is not None and action.isEnabled() and not action.isSeparator():
            self.setActiveAction(action)


class _FrequentCommandMenu(_TerminalPopupMenu):
    hovered_row = None
    command_hint = None

    undo_action = None
    previous_page = next_page = None

    def __init__(self, *args):
        super().__init__(*args)
        self.undo_timer = QTimer(self, singleShot=True)
        self.undo_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.undo_timer.timeout.connect(self._expire_undo)
        self.sync_timer = QTimer(self, interval=250)
        self.sync_timer.timeout.connect(self._sync)
        self.sync_callback = None
        self.options = None
        self.undo_unavailable = None

    @staticmethod
    def file_stamp():
        try:
            stat = get_config_path().stat()
            return stat.st_ino, stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_timer.start()

    def _sync(self):
        if (self.sync_callback is None or not self.isVisible() or QApplication.mouseButtons()
                or self.options is not None and self.options.isVisible()):
            return
        stamp = self.file_stamp()
        if stamp != self.config_stamp:
            self.config_stamp = stamp
            self.sync_callback()

    def _row_options(self, row, pos):
        self.hide_command_hint()
        if self.options is not None:
            self.options.close()
            self.options.deleteLater()
        self.options = _TerminalPopupMenu(self)
        self.options.addAction(t("ctx.copy" if sys.platform == "darwin" else "ctx.copy_win"), row.copy_command)
        self.options.addAction(t("palette.edit_preset"), row.edit_preset)
        self.options.popup(pos)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def _expire_undo(self):
        if self.undo_action is not None:
            self.undo_action.setVisible(False)
            self.undo_action = None

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.RightButton:
            event.accept()
            if isinstance(action, QWidgetAction):
                self._row_options(action.defaultWidget(), event.globalPosition().toPoint())
            return
        if (event.button() == Qt.MouseButton.LeftButton and action is not None
                and action in (self.previous_page, self.next_page)):
            event.accept()
            action.trigger()
            return
        super().mouseReleaseEvent(event)

    def event(self, event):
        if event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress):
            action = self.activeAction()
            row = action.defaultWidget() if isinstance(action, QWidgetAction) else None
            key, mods = event.key(), event.modifiers()
            callback = None
            if event.matches(QKeySequence.StandardKey.Undo):
                callback = self.undo_action.trigger if self.undo_action is not None else self.undo_unavailable
            elif key == Qt.Key.Key_PageDown and self.next_page is not None:
                callback = self.next_page.trigger
            elif key == Qt.Key.Key_PageUp and self.previous_page is not None:
                callback = self.previous_page.trigger
            elif (key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)
                  and action is not None and action in (self.previous_page, self.next_page)):
                callback = action.trigger
            elif row is not None:
                if event.matches(QKeySequence.StandardKey.Copy):
                    callback = row.copy_command
                elif key == Qt.Key.Key_P and mods == Qt.KeyboardModifier.ControlModifier:
                    callback = row.pin_button.click
                elif key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) and not mods:
                    callback = row.remove_button.click
                elif (row.pinned and mods == Qt.KeyboardModifier.ShiftModifier
                      and key in (Qt.Key.Key_Up, Qt.Key.Key_Down)):
                    callback = functools.partial(row.move_pin, -1 if key == Qt.Key.Key_Up else 1)
            if callback is not None:
                event.accept()
                if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
                    callback()
                return True
        return super().event(event)

    def show_command_hint(self, label):
        if not self.isVisible() or not label.rect().contains(label.mapFromGlobal(QCursor.pos())):
            return
        command = label.toolTip()
        if not command:
            self.hide_command_hint()
            return
        if self.command_hint is None:
            hint = QLabel(self, flags=Qt.WindowType.ToolTip
                          | Qt.WindowType.WindowTransparentForInput
                          | Qt.WindowType.WindowDoesNotAcceptFocus)
            hint.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            hint.setTextFormat(Qt.TextFormat.PlainText)
            hint.setStyleSheet("""
                QLabel {
                    background: #2d2d44;
                    color: #f0f0f5;
                    border: 1px solid #3d3d5c;
                    padding: 6px 8px;
                }
            """)
            self.command_hint = hint
        hint = self.command_hint
        if hint.isVisible() and getattr(hint, "original", None) == command:
            return
        hint.original = command
        # Keep the full batch for copying. Bound text measurement and break up
        # long unspaced paths so a tooltip never loses its right edge.
        preview = command[:4096]
        if len(preview) != len(command):
            preview += "…"
        bounds = self.screen().availableGeometry().adjusted(4, 4, -4, -4)
        metrics = hint.fontMetrics()
        max_width = max(1, min(bounds.width(), 520) - 22)

        def wrap_token(match):
            token = match.group()
            lines = []
            while token and metrics.horizontalAdvance(token) > max_width:
                lo, hi = 1, len(token)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if metrics.horizontalAdvance(token[:mid]) <= max_width:
                        lo = mid
                    else:
                        hi = mid - 1
                lines.append(token[:lo])
                token = token[lo:]
            return "\n".join([*lines, token])

        preview = re.sub(r"\S{16,}", wrap_token, preview)
        hint.setText(preview)
        # Measure the text before Qt picks a default wrapping width.
        hint.setWordWrap(False)
        width = min(hint.sizeHint().width(), bounds.width(), 520)
        hint.setWordWrap(True)
        height = min(hint.heightForWidth(width), bounds.height())
        hint.resize(width, height)
        top = label.mapToGlobal(QPoint(0, 0))
        # Keep the pointer clear of the hint even when opening at a screen edge.
        below = max(self.frameGeometry().bottom() + 5, top.y() + label.height() + 4)
        above = min(self.frameGeometry().top(), top.y()) - height - 4
        if below + height - 1 <= bounds.bottom():
            y = below
        elif above >= bounds.top():
            y = above
        else:
            row_bottom = top.y() + label.height() + 4
            space_above = top.y() - bounds.top() - 4
            space_below = bounds.bottom() - row_bottom + 1
            y = row_bottom if space_below >= space_above else max(bounds.top(), top.y() - height - 4)
            hint.resize(width, min(height, max(space_above, space_below)))
        x = max(bounds.left(), min(top.x(), bounds.right() - width + 1))
        if hint.heightForWidth(width) > hint.height():
            lo, hi = 0, len(preview)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                hint.setText(preview[:mid] + "…")
                if hint.heightForWidth(width) <= hint.height():
                    lo = mid
                else:
                    hi = mid - 1
            hint.setText(preview[:lo] + "…")
        hint.move(x, max(bounds.top(), min(y, bounds.bottom() - hint.height() + 1)))
        hint.show()

    def hide_command_hint(self):
        if self.command_hint is not None:
            self.command_hint.hide()

    def show_remove_at(self, point):
        action = self.actionAt(point)
        row = action.defaultWidget() if isinstance(action, QWidgetAction) else None
        if row is self.hovered_row:
            if row is not None and not row.command_label.geometry().contains(row.mapFrom(self, point)):
                self.hide_command_hint()
            return
        self.clear_hover()
        self.hovered_row = row
        if row is not None:
            row.remove_button.show()
            row.pin_button.show()

    def clear_hover(self):
        self.hide_command_hint()
        if self.hovered_row is not None:
            self.hovered_row.remove_button.hide()
            if not self.hovered_row.pinned:
                self.hovered_row.pin_button.hide()
            self.hovered_row = None

    def mouseMoveEvent(self, event):
        self.show_remove_at(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self.clear_hover()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.sync_timer.stop()
        self.clear_hover()
        super().hideEvent(event)


class _FrequentCommandRow(QWidget):
    """A normal menu action with an independent remove button at the trailing edge."""

    def __init__(self, action, label, title, command, forget, count, pinned, toggle_pin, scopes):
        super().__init__()
        self.action = action
        self.setMouseTracking(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 3, 0)
        layout.setSpacing(6)
        self.source_icons = []
        for local in sorted(scopes, reverse=True):
            icon = QLabel()
            kind = QStyle.StandardPixmap.SP_DirIcon if local else QStyle.StandardPixmap.SP_ComputerIcon
            icon.setPixmap(self.style().standardIcon(kind).pixmap(14, 14))
            icon.setAccessibleName(t("ctx.local_quick_commands" if local else "palette.quick_commands_global"))
            icon.setToolTip(command)
            icon.installEventFilter(self)
            icon.setMouseTracking(True)
            self.source_icons.append(icon)
            layout.addWidget(icon)
        text = QLabel(label)
        self.command_label = text
        text.setTextFormat(Qt.TextFormat.PlainText)
        text.setMouseTracking(True)
        text.setToolTip(command)
        text.installEventFilter(self)
        text.setStyleSheet("color: #eaeaea; background: transparent;")
        layout.addWidget(text, 1)
        remove = QToolButton()
        # Keep a release outside the button from falling through to the command.
        remove.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        remove.setText("×")
        hint = t("ctx.forget_recent_command", name=title)
        remove.setAccessibleName(hint)
        remove.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        extent = max(22, self.fontMetrics().height() + 6)
        remove.setFixedSize(extent, extent)
        remove.setStyleSheet("""
            QToolButton { color: #c5c5d3; background: transparent; border: none; }
            QToolButton:hover, QToolButton:pressed { color: white; }
        """)
        policy = remove.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        remove.setSizePolicy(policy)
        self.remove_button = remove
        remove.installEventFilter(self)
        remove.hide()
        remove.clicked.connect(forget)
        self.count_label = QLabel(count)
        self.count_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.count_label.setStyleSheet("color: #bfc0d2; background: transparent;")
        layout.addWidget(self.count_label)
        pin = self.pin_button = QToolButton()
        self.pinned = pinned
        pin.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
        pin.setText("★" if pinned else "☆")
        pin.setAccessibleName(t("ctx.unpin_frequent" if pinned else "ctx.pin_frequent"))
        shortcut = QKeySequence("Ctrl+P").toString(QKeySequence.SequenceFormat.NativeText)
        pin.setToolTip(f"{pin.accessibleName()} ({shortcut})" + (" · Shift+↑/↓" if pinned else ""))
        pin.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        pin.setFixedSize(extent, extent)
        pin.setSizePolicy(policy)
        pin.setStyleSheet(remove.styleSheet().replace("#c5c5d3", "#ffc86b" if pinned else "#c5c5d3"))
        pin.clicked.connect(toggle_pin)
        pin.installEventFilter(self)
        if not pinned:
            pin.hide()
        layout.addWidget(pin)
        layout.addWidget(remove)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.ToolTip:
            self.parentWidget().show_command_hint(watched)
            return True
        if (event.type() == QEvent.Type.Enter and watched is self.remove_button
                and watched.rect().contains(watched.mapFromGlobal(QCursor.pos()))):
            self.parentWidget().hide_command_hint()
        return super().eventFilter(watched, event)

    def enterEvent(self, event):
        super().enterEvent(event)
        # Showing a tooltip window can deliver a queued Enter for another row.
        pointer = self.mapFromGlobal(QCursor.pos())
        if self.rect().contains(pointer):
            menu = self.parentWidget()
            menu.show_remove_at(self.mapTo(menu, pointer))

    def mouseReleaseEvent(self, event):
        menu = self.parentWidget()
        target = menu.childAt(self.mapTo(menu, event.position().toPoint()))
        if event.button() == Qt.MouseButton.LeftButton and isinstance(target, QToolButton):
            # A press on the label followed by a release on × cancels both actions.
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        # QMenu skips the normal selected background for QWidgetAction rows.
        if self.parentWidget().activeAction() is self.action:
            painter = QPainter(self)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#667eea"))
            painter.drawRoundedRect(self.rect(), 3, 3)


class _QuickCommandList(QListWidget):
    category_role = Qt.ItemDataRole.UserRole + 1
    keyboard_activated = pyqtSignal(QListWidgetItem)

    def measured_height(self, limit):
        height = 2 * self.frameWidth()
        # The category chevron and font fallback can change a row's height.
        for row in range(self.count()):
            height += self.sizeHintForRow(row)
            if height >= limit:
                return limit
        return height

    def item_at_pointer(self, pointer):
        viewport = self.viewport()
        point = viewport.mapFromGlobal(pointer)
        return self.itemAt(point) if viewport.rect().contains(point) else None

    def highlight_item(self, item):
        if item is not None and item.flags() & Qt.ItemFlag.ItemIsSelectable:
            menu = self.parentWidget()
            if menu.activeAction() in menu.footer_actions:
                menu.setActiveAction(menu.command_list_action)
            if self.currentItem() is not item:
                self.setCurrentItem(item)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        self.highlight_item(self.itemAt(event.position().toPoint()))

    def current_category(self):
        item = self.currentItem()
        return item.data(self.category_role) if item is not None else None

    def keyPressEvent(self, event):
        # Let the enclosing menu handle submenu navigation and dismissal.
        key = event.key()
        menu = self.parentWidget()
        if menu.activeAction() in menu.footer_actions:
            event.ignore()
            return
        item = self.currentItem()
        if key == Qt.Key.Key_Right and self.current_category() is not None:
            self.keyboard_activated.emit(item)
            event.accept()
            return
        if (key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Escape)
                or (menu.footer_actions and key == Qt.Key.Key_Down
                    and self.currentRow() in (-1, self.count() - 1))):
            event.ignore()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if item is not None:
                self.keyboard_activated.emit(item)
            event.accept()
            return
        super().keyPressEvent(event)


class _CommandCategoryDelegate(QStyledItemDelegate):
    def __init__(self, parent):
        super().__init__(parent)
        self._arrow = parent.style().standardIcon(QStyle.StandardPixmap.SP_ArrowRight)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.data(_QuickCommandList.category_role) is not None:
            option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration
            option.icon = self._arrow
            option.decorationPosition = QStyleOptionViewItem.Position.Right
            option.decorationSize = QSize(12, 12)


class _QuickCommandFilter(CommandSearchEdit):
    def keyPressEvent(self, event):
        if self.composing:
            super().keyPressEvent(event)
            event.accept()
            return
        commands = self.parentWidget().command_list
        key = event.key()
        if (key in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Return, Qt.Key.Key_Enter)
                or (key == Qt.Key.Key_Right and not self.text()
                    and commands.current_category() is not None)):
            commands.keyPressEvent(event)
        else:
            super().keyPressEvent(event)


class _QuickCommandMenu(_TerminalPopupMenu):
    command_list = None
    command_list_action = None
    search_toggle = None
    search_action = None

    footer_actions = ()
    popup_bounds = None

    def install_search(self, separator, enabled):
        toggle = self.addAction(t("ctx.show_command_search"))
        toggle.setCheckable(True)
        toggle.setChecked(enabled)
        self.search_toggle = toggle
        self.footer_actions = tuple(self.actions()[self.actions().index(separator) + 1:])
        search = _QuickCommandFilter(self)
        search.setPlaceholderText(t("ctx.filter_commands"))
        search.setAccessibleName(search.placeholderText())
        search.setClearButtonEnabled(True)
        search_action = QWidgetAction(self)
        search_action.setDefaultWidget(search)
        self.insertAction(separator, search_action)
        self.search_action = search_action
        self.search_box = search

    def measure_controls(self, available, width_limit, widest):
        font = self.fontMetrics()
        row_height = font.height() + 12
        footer_width = max(font.horizontalAdvance(action.text()) +
                           (font.horizontalAdvance("✓") + 8 if action.isCheckable() else 0)
                           for action in self.footer_actions)
        # Keep the command width capped but make room for localized footer
        # labels and the checkmark when the screen has enough space.
        width = max(min(width_limit, max(240, widest + 48)),
                    min(available.width() - 12, footer_width + 36))
        # Measure the fixed controls before inserting the scrollable list.
        # QMenu caches QWidgetAction rectangles while a popup is open.
        self.popup_bounds = available.adjusted(0, 8, 0, -8)
        controls = {}
        for show_search in (True, False):
            self.search_action.setVisible(show_search)
            controls[show_search] = self.sizeHint().height()
        # The separator gains vertical padding once a list precedes it.
        height_limits = {state: max(row_height, self.popup_bounds.height() - height - 12)
                         for state, height in controls.items()}
        return width, height_limits

    def fit_vertical_position(self):
        bounds = self.popup_bounds
        if bounds is not None:
            bottom_limit = bounds.bottom() - self.height() + 1
            y = max(bounds.top(), min(self.y(), bottom_limit))
            if y != self.y():
                self.move(self.x(), y)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.footer_actions or self.command_list is None:
            return
        commands = self.command_list
        # List rows use 12px of padding plus the style's text margin.
        margin = commands.style().pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, commands) + 1
        text_x = commands.viewport().mapTo(self, QPoint(0, 0)).x() + 12 + margin
        painter = QPainter(self)
        for action in self.footer_actions:
            rect = self.actionGeometry(action)
            if not event.rect().intersects(rect):
                continue
            painter.fillRect(rect, QColor("#26263a"))
            if action is self.activeAction():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#667eea"))
                painter.drawRoundedRect(rect, 3, 3)
            painter.setPen(QColor("#f0f0f5"))
            label = rect.adjusted(text_x - rect.left(), 0, -12, 0)
            align = Qt.AlignmentFlag.AlignVCenter
            if action.isCheckable():
                if action.isChecked():
                    painter.drawText(label, align | Qt.AlignmentFlag.AlignRight, "✓")
                label.adjust(0, 0, -painter.fontMetrics().horizontalAdvance("✓") - 8, 0)
            text = painter.fontMetrics().elidedText(action.text(), Qt.TextElideMode.ElideRight, label.width())
            painter.drawText(label, align | Qt.AlignmentFlag.AlignLeft, text)

    def showEvent(self, event):
        super().showEvent(event)
        if self.command_list is not None:
            self.fit_vertical_position()
            focus = self.command_list
            if self.search_action is not None and self.search_action.isVisible():
                focus = self.search_box
            focus.setFocus()

    def mouseReleaseEvent(self, event):
        if (self.search_toggle is not None and event.button() == Qt.MouseButton.LeftButton
                and self.actionAt(event.position().toPoint()) is self.search_toggle):
            self.search_toggle.trigger()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        active = self.activeAction()
        if (self.footer_actions and active is self.footer_actions[0]
                and event.key() == Qt.Key.Key_Up):
            last = self.command_list.count() - 1
            item = self.command_list.item(last)
            if item is not None and item.flags() & Qt.ItemFlag.ItemIsSelectable:
                self.setActiveAction(self.command_list_action)
                self.command_list.setCurrentRow(last)
                return
        if (active is not None and active.isCheckable()
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)):
            active.trigger()
            if active is not self.search_toggle:
                self.close()
                self.parentWidget().close()
            return
        if (self.command_list is not None and self.search_action is not None and self.search_action.isVisible()
                and event.text() and event.text().isprintable()):
            self.search_box.setFocus()
            self.search_box.keyPressEvent(event)
            return
        if (self.command_list is not None
                and self.activeAction() in (None, self.search_action, self.command_list_action)
                and event.key() not in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Escape)):
            # A submenu opened by hovering may receive keys before its list has focus.
            self.command_list.keyPressEvent(event)
            if event.isAccepted():
                return
            # Down from the last command enters the fixed footer.
            if event.key() == Qt.Key.Key_Down:
                self.setActiveAction(self.command_list_action)
        super().keyPressEvent(event)


class _CommandCategoryMenu(_QuickCommandMenu):
    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Escape):
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)


class _CommandCategoryCascade(QObject):
    """Anchor category popups to rows inside a QWidgetAction."""

    def __init__(self, menu, available, open_category):
        super().__init__(menu)
        self.menu = menu
        self.available = available
        self.open_category = open_category
        self.popup = None
        self.row = None
        self.pending = None
        self.switch_timer = QTimer(self, interval=75, singleShot=True)
        self.switch_timer.timeout.connect(self.switch_category)
        # A popup grab can keep the parent from receiving native mouse moves.
        self.pointer_timer = QTimer(self, interval=16, timerType=Qt.TimerType.PreciseTimer)
        self.pointer_timer.timeout.connect(lambda: self.track_pointer(QCursor.pos()))
        menu.aboutToShow.connect(self.start)
        menu.aboutToHide.connect(self.stop)
        menu.command_list.verticalScrollBar().valueChanged.connect(self.reset)
        self.start()

    def start(self):
        self.reset()
        QApplication.instance().installEventFilter(self)

    def cancel_switch(self):
        self.switch_timer.stop()
        self.pending = None

    def reset(self):
        self.cancel_switch()
        if self.popup is not None:
            self.popup.close()
        self.pointer = QCursor.pos()

    def stop(self):
        QApplication.instance().removeEventFilter(self)
        self.reset()

    def eventFilter(self, watched, event):
        event_type = event.type()
        if event_type not in (QEvent.Type.MouseMove, QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress):
            return False
        active = QApplication.activePopupWidget()
        if isinstance(watched, QWidget) and active is not None and active in (self.menu, self.popup):
            if event_type == QEvent.Type.MouseMove:
                pointer = event.globalPosition().toPoint()
                if self.popup is not None:
                    # A move queued before the popup grabbed the mouse can
                    # arrive after it opens, with an outdated global position.
                    current = QCursor.pos()
                    if (current - pointer).manhattanLength() > 2:
                        self.track_pointer(current)
                        return True
                self.track_pointer(pointer)
            else:
                self.cancel_switch()
        return False

    def item_at_pointer(self, pointer):
        commands = self.menu.command_list
        item = commands.item_at_pointer(pointer)
        if item is not None:
            return item
        # Treat the small divider below the highlighted last category as
        # part of its hover area, without covering any footer action.
        current = commands.currentItem()
        if current is None or commands.row(current) != commands.count() - 1:
            return None
        if current.data(commands.category_role) is None:
            return None
        viewport = commands.viewport()
        row_rect = commands.visualItemRect(current)
        point = viewport.mapFromGlobal(pointer)
        if not viewport.rect().contains(row_rect):
            return None
        if not (row_rect.left() <= point.x() <= row_rect.right()
                and viewport.height() <= point.y() <= row_rect.bottom() + 8):
            return None
        action = self.menu.actionAt(self.menu.mapFromGlobal(pointer))
        return current if action is None or action.isSeparator() else None

    def track_pointer(self, pointer):
        if pointer == self.pointer:
            return
        self.pointer = pointer
        if self.popup is not None and self.popup.frameGeometry().contains(pointer):
            self.cancel_switch()
            self.menu.command_list.highlight_item(self.row)
            listing = self.popup.command_list
            listing.highlight_item(listing.item_at_pointer(pointer))
            return
        if not self.menu.frameGeometry().contains(pointer):
            self.cancel_switch()
            return
        commands = self.menu.command_list
        item = self.item_at_pointer(pointer)
        if item is not None:
            commands.highlight_item(item)
        else:
            action = self.menu.actionAt(self.menu.mapFromGlobal(pointer))
            if action in self.menu.footer_actions:
                self.menu.setActiveAction(action)
        category = item is not None and item.data(commands.category_role) is not None
        same_category = self.popup is not None and item is self.row
        if same_category or (self.popup is None and not category):
            self.cancel_switch()
            return
        target = item if category else None
        # Moving within one row must keep its original hover deadline.
        if not self.switch_timer.isActive() or self.pending is not target:
            self.pending = target
            self.switch_timer.start()

    def switch_category(self):
        item = self.pending
        self.pending = None
        pointer = QCursor.pos()
        current = self.item_at_pointer(pointer)
        if not self.menu.frameGeometry().contains(pointer):
            self.track_pointer(pointer)
            return
        if self.popup is not None and (current is self.row or self.popup.frameGeometry().contains(pointer)):
            self.track_pointer(pointer)
            return
        category = current is not None and current.data(_QuickCommandList.category_role) is not None
        if (current if category else None) is not item:
            self.track_pointer(pointer)
            return
        if item is not None:
            self.open_category(item, False)
        elif self.popup is not None:
            self.popup.close()

    def show(self, item, child, keyboard):
        if self.popup is not None:
            self.popup.close()
        commands = self.menu.command_list
        self.menu.setActiveAction(self.menu.command_list_action)
        commands.setCurrentItem(item)
        commands.scrollToItem(item)
        self.popup = child
        self.row = item
        self.cancel_switch()

        def clear():
            self.pointer_timer.stop()
            self.popup = self.row = None
            child.deleteLater()

        child.aboutToHide.connect(clear)
        frame = self.menu.frameGeometry()
        left = frame.left() - self.available.left()
        right = self.available.right() - frame.right()
        size = child.sizeHint()
        width = size.width()
        # Continue away from the context menu to keep the previous level reachable.
        parent_frame = self.menu.parentWidget().frameGeometry()
        open_right = frame.center().x() >= parent_frame.center().x()
        room = right if open_right else left
        opposite = left if open_right else right
        if room < min(width, 180) and opposite > room:
            open_right = not open_right
            room = opposite
        if room < width:
            # Retain a readable strip even on very narrow displays.
            child.command_list.setMinimumWidth(0)
            child.setFixedWidth(max(min(width, 120), room))
            width = child.width()
        x = frame.right() + 1 if open_right else frame.left() - width
        x = max(self.available.left(), min(x, self.available.right() - width + 1))
        anchor = commands.viewport().mapToGlobal(commands.visualItemRect(item).topLeft())
        bounds = child.popup_bounds
        y = max(bounds.top(), min(anchor.y(), bounds.bottom() - size.height() + 1))
        child.popup(QPoint(x, y))
        if self.popup is child and child.isVisible():
            self.pointer_timer.start()
            if keyboard:
                child.command_list.setCurrentRow(0)


def _history_gesture(method):
    """一次用户手势（双击选词/三击选行/Cmd 悬停 URL）只拍一次历史快照。

    这些手势内部逐行调用 _get_line_text / _is_row_soft_wrapped /
    _row_count_total，每个都经 _get_history_top() 整拷 scrollback deque；
    双击一次可达数百次 O(N) 拷贝。装饰后手势期间 _get_history_top 复用同一份
    快照（历史行对象推入后不再 mutate，快照内容与实时一致）。
    """
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._history_snapshot_scope():
            return method(self, *args, **kwargs)
    return wrapper


class TerminalMenuMixin:
    def _shortcut_hint(self, action_id, default_seq):
        """Show the window action's current binding, including focus-dependent shortcuts."""
        action = getattr(self.window(), 'shortcut_actions', {}).get(action_id)
        sequence = action.shortcut() if action is not None else QKeySequence(default_seq)
        native = sequence.toString(QKeySequence.SequenceFormat.NativeText)
        return f"  ({native})" if native else ""

    def _show_terminal_menu(self, popup_pos, terminal):
        window = self.window()
        # 使用窗口作为父对象，确保菜单与正确的顶级窗口关联
        menu = _TerminalContextMenu(window if window else self)
        menu.setToolTipsVisible(True)

        empty = terminal is None

        def action(key, callback=None, shortcut=None):
            hint = self._shortcut_hint(*shortcut) if shortcut else ""
            item = menu.addAction(t(key) + hint)
            item.setEnabled(callback is not None)
            if callback is not None:
                item.triggered.connect(callback)
            return item

        action("shortcuts.act.new_terminal",
               window._new_terminal if empty else self.new_terminal_requested.emit,
               ("new_terminal", "Ctrl+N"))
        menu.addSeparator()
        if not empty:
            action("ctx.rename_split", self.rename_split_requested.emit)
            scroll_menu = _TerminalPopupMenu(t("ctx.scroll_sensitivity"), menu)
            cur_sens = self.scroll_sensitivity()
            sens_group = QActionGroup(scroll_menu)
            sens_group.setExclusive(True)
            for factor in self.SCROLL_SENSITIVITY_CHOICES:
                act = QAction(t("ctx.scroll_sensitivity_item", factor=f"{factor:g}"),
                              scroll_menu)
                act.setCheckable(True)
                act.setChecked(abs(cur_sens - factor) < 0.01)
                sens_group.addAction(act)
                act.triggered.connect(
                    lambda checked=False, f=factor: self.set_scroll_sensitivity(f))
                scroll_menu.addAction(act)
            menu.addMenu(scroll_menu)
            self.add_output_marker_action(menu)
            terminal.add_independent_font_size_action(menu)

            if self._mouse_mode:
                forward_clicks = menu.addAction(t("ctx.forward_tui_clicks"))
                forward_clicks.setCheckable(True)
                forward_clicks.setChecked(self._mouse_click_forward_enabled)
                forward_clicks.toggled.connect(self.set_mouse_click_forward_enabled)
                owner = getattr(self, '_owner_window', None)
                if owner is not None:
                    forward_clicks.toggled.connect(owner._write_workspace_snapshot)

            menu.addSeparator()
            action("ctx.copy" if sys.platform == "darwin" else "ctx.copy_win",
                   self._copy_selection_to_clipboard)
            action("ctx.paste" if sys.platform == "darwin" else "ctx.paste_win",
                   self._paste_from_clipboard)
            menu.addSeparator()
        if empty or (self.quick_commands_provider and self.quick_commands_provider()):
            self._add_quick_command_menu(menu, popup_pos, "ctx.quick_commands",
                lambda submenu: self._populate_quick_command_presets(
                    submenu, window.presets if empty else self.quick_commands_provider(),
                    t("palette.quick_commands_global")),
                window._add_new_preset if empty else self.add_command_requested,
                window._manage_presets if empty else self.manage_presets_requested, "ctx.manage_presets")
        show_recent = getattr(window, "_show_recent_local_commands", False)
        if show_recent:
            recent = _FrequentCommandMenu(t("ctx.recent_commands"), menu)
            menu.addMenu(recent)
            recent.aboutToShow.connect(lambda: self._populate_recent_commands(recent))
        local_menu = self._add_quick_command_menu(menu, popup_pos, "ctx.local_quick_commands",
            self._populate_local_commands_menu,
            window._add_new_local_preset if empty else self.add_local_command_requested,
            window._manage_local_presets if empty else self.manage_local_presets_requested, "ctx.manage_local_presets")
        toggle = local_menu.addAction(t("ctx.show_recent_commands"))
        toggle.setCheckable(True)
        toggle.setChecked(show_recent)
        def set_recent_visible(checked):
            window._show_recent_local_commands = checked
            checkpoint = getattr(window, "_write_workspace_snapshot", None)
            if checkpoint is not None:
                checkpoint()

        toggle.toggled.connect(set_recent_visible)
        menu.addSeparator()
        action("ctx.open_current_dir", (lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(window._window_cwd)))
               if empty else self._open_current_directory)
        action("ctx.copy_current_dir", (lambda: QApplication.clipboard().setText(window._window_cwd))
               if empty else self._copy_current_directory)
        if not empty:
            menu.addSeparator()
            action("ctx.refresh", self.refresh_terminal).setToolTip(t("ctx.refresh.tip"))
            action("ctx.clear_scrollback", self.clear_scrollback if self._get_history_count() else None
                   ).setToolTip(t("ctx.clear_scrollback.tip"))
            menu.addSeparator()
            action("ctx.search", self._show_search_bar)
            action("ctx.select_all", self._select_all)
            if self._has_selection():
                action("ctx.clear_selection", self._clear_selection)
            menu.addSeparator()
            owner = getattr(self, '_owner_window', None)
            if owner is not None and hasattr(owner, '_on_spring_mode_toggled'):
                spring = menu.addAction(t("ctx.spring_mode"))
                spring.setCheckable(True)
                spring.setChecked(owner._spring_mode_enabled)
                spring.toggled.connect(lambda on: owner._on_spring_mode_toggled(
                    Qt.CheckState.Checked.value if on else Qt.CheckState.Unchecked.value))
            action("toolbar.split", self.split_horizontal_requested.emit, ("split_h", "Ctrl+Shift++"))
            action("ctx.split_vertical", self.split_vertical_requested.emit, ("split_v", "Ctrl+Shift+-"))
            action("ctx.close_split", self.close_split_requested.emit, ("close_tab", "Ctrl+W"))
            action("ctx.move_split_left", self.move_split_left_requested.emit)
            action("ctx.move_split_up", self.move_split_up_requested.emit)
        menu.exec(popup_pos)
        menu.deleteLater()

    def _command_menu_target(self):
        if isinstance(self, TerminalTabWidget):
            return self.window(), None, lambda: self.count() == 0
        owner = getattr(self, '_owner_window', None)
        return owner, self, owner._quick_command_target_guard(self) if owner is not None else None

    def _populate_recent_commands(self, menu, page=None, selected=None):
        # Keep the remove buttons under the pointer when the widest row is deleted.
        # On the next opening, size the submenu for its current entries again.
        menu.setMinimumWidth(menu.width() if menu.isVisible() else 0)
        menu.clear_hover()
        menu.undo_timer.stop()
        menu.undo_action = None
        menu.next_page = menu.previous_page = None
        # Refreshing from a × click must let its button finish processing the release.
        for action in menu.actions():
            menu.removeAction(action)
            action.deleteLater()
        owner, target, current = self._command_menu_target()
        if owner is not None:
            cwd = owner._window_cwd
            if not hasattr(owner, "_removed_commands"):
                owner._removed_commands = []
            history = owner._removed_commands

            def refresh(saved, selected=None, target_page=None):
                if not saved:
                    owner.statusbar.showMessage(t("status.config_save_failed"), 5000)
                    return
                # Refresh must not silently bind an open menu to a replacement
                # shell or foreground job. Check the original session first.
                if owner._window_cwd != cwd or not current():
                    menu.close()
                    owner.statusbar.showMessage(t("palette.selection_changed"), 4000)
                    return
                self._populate_recent_commands(menu, page if target_page is None else target_page, selected)
                if target_page is not None and not save_page(cwd, menu.page):
                    owner.statusbar.showMessage(t("status.config_save_failed"), 5000)
                menu.adjustSize()
                bounds = menu.screen().availableGeometry()
                menu.move(max(bounds.left(), min(menu.x(), bounds.right() - menu.width() + 1)),
                          max(bounds.top(), min(menu.y(), bounds.bottom() - menu.height() + 1)))
                menu.show_remove_at(menu.mapFromGlobal(QCursor.pos()))
                if selected is not None:
                    for action in menu.actions():
                        if isinstance(action, QWidgetAction) and action.defaultWidget().commands == selected:
                            menu.setActiveAction(action)
                            break

            # Reserve room for the count, star and remove button before eliding.
            metrics = menu.fontMetrics()
            parent = menu.parentWidget()
            screen = parent.screen() if isinstance(parent, QMenu) else menu.screen()
            available = screen.availableGeometry().width() - 2 * max(22, metrics.height() + 6) - 56
            menu.config_stamp = menu.file_stamp()
            config = read_config()
            snapshot = menu_state(config, cwd)

            def sync():
                if owner._window_cwd != cwd:
                    menu.close()
                    return
                if menu_state(read_config(), cwd) == snapshot:
                    return
                action = menu.activeAction()
                selected = action.defaultWidget().commands if isinstance(action, QWidgetAction) else None
                refresh(True, selected)

            menu.sync_callback = sync
            menu.undo_unavailable = lambda: owner.statusbar.showMessage(t("ctx.undo_unavailable"), 5000)
            groups = frequent_presets(cwd, owner.local_presets, owner.presets, config=config,
                                      maintain=owner._local_commands_valid)
            show_clear = bool(groups) or has_command_history(config, cwd)
            # Qt can put QWidgetAction rows in a second column beyond the
            # screen edge. Reserve height for navigation, undo and clear.
            height = max(22, metrics.height() + 6)
            page_size = max(1, (screen.availableGeometry().height() - 5 * (height + 12) - 32) // height)
            if page is None:
                page = saved_page(config, cwd)
            if selected is not None:
                for index, group in enumerate(groups):
                    if tuple(group.preset['commands']) == selected:
                        page = index // page_size
                        break
            page = min(page, max(0, len(groups) - 1) // page_size)
            menu.page = page
            start = page * page_size
            if page:
                menu.previous_page = menu.addAction("↑  " + t("history.prev_page"),
                                                    lambda: refresh(True, target_page=page - 1))
            pin_keys = QKeySequence("Ctrl+P").toString(QKeySequence.SequenceFormat.NativeText)
            undo_keys = QKeySequence(QKeySequence.StandardKey.Undo).toString(QKeySequence.SequenceFormat.NativeText)
            shortcuts = (f"{t('explorer.run')} ↵  ·  {t('ctx.pin_frequent')} {pin_keys}  ·  Shift+↑/↓\n"
                         f"{t('ctx.copy' if sys.platform == 'darwin' else 'ctx.copy_win')}  ·  "
                         f"{t('quick_launch.remove')} Delete  ·  {t('quick_launch.undo')} {undo_keys}")
            for group in groups[start:start + page_size]:
                count = t("ctx.frequent_count", count=group.count)
                label_width = max(1, min(440, available - metrics.horizontalAdvance(count) - 20 * len(group.scopes)))
                preset = group.preset
                entry = owner._quick_command_entry(target, preset, cwd if group.local else None,
                                                   menu.title(), current, merged=True)
                if entry is None:
                    continue

                commands, aliases = tuple(preset['commands']), tuple(group.names)

                def forget(checked=False, name=preset.get('name'), commands=commands, aliases=aliases):
                    if owner._window_cwd == cwd:
                        removed = []
                        saved = forget_local_command(cwd, name, commands, aliases, removed=removed)
                        if saved and removed:
                            remember_removal(history, removed[0])
                        refresh(saved)

                def toggle_pin(checked=False, commands=commands, pinned=group.pinned, aliases=aliases):
                    if owner._window_cwd == cwd:
                        refresh(pin_command(cwd, commands, not pinned, aliases), commands)

                def reorder(step, commands=commands):
                    if owner._window_cwd == cwd:
                        visible = (g.preset["commands"] for g in groups if g.pinned)
                        refresh(move_pin(cwd, commands, step, visible), commands)

                action = QWidgetAction(menu)
                label = metrics.elidedText(entry.title, Qt.TextElideMode.ElideMiddle, label_width)
                action.setText(label.replace("&", "&&"))

                def run(_checked=False, entry=entry):
                    menu.close()
                    parent = menu.parentWidget()
                    if isinstance(parent, QMenu):
                        parent.close()
                    entry.run()

                action.triggered.connect(run)
                source = " / ".join(t("ctx.local_quick_commands" if local else "palette.quick_commands_global")
                                    for local in sorted(group.scopes, reverse=True))

                def copy_command(checked=False, commands=commands):
                    QApplication.clipboard().setText("\n".join(commands))

                def edit_preset(checked=False, entry=entry, preset=preset, commands=commands, local=group.local):
                    if (owner._window_cwd != cwd or tuple(preset.get("commands") or ()) != commands
                            or owner._palette_preset_row(preset, cwd if local else None) is None):
                        owner.statusbar.showMessage(t("palette.selection_changed"), 4000)
                        return
                    menu.close()
                    parent = menu.parentWidget()
                    if isinstance(parent, QMenu):
                        parent.close()
                    entry.edit()

                hint = f"{source} · {count}\n{shortcuts}\n{entry.search_text}"
                row = _FrequentCommandRow(action, label, entry.title, hint, forget, count,
                                          group.pinned, toggle_pin, group.scopes)
                row.copy_command = copy_command
                row.edit_preset = edit_preset
                row.commands = commands
                row.move_pin = reorder
                action.setDefaultWidget(row)
                menu.addAction(action)

            if start + page_size < len(groups):
                menu.next_page = menu.addAction("↓  " + t("history.next_page"),
                                                lambda: refresh(True, target_page=page + 1))

            def clear_history():
                if owner._window_cwd != cwd:
                    return
                box = owner._make_styled_message_box(
                    QMessageBox.Icon.Question, t("ctx.recent_commands"), t("ctx.clear_frequent_confirm"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
                box.setDefaultButton(QMessageBox.StandardButton.Cancel)
                box.setTextFormat(Qt.TextFormat.PlainText)
                box.setInformativeText(str(cwd))
                try:
                    if box.exec() == QMessageBox.StandardButton.Yes and owner._window_cwd == cwd:
                        if not clear_project_commands(cwd):
                            owner.statusbar.showMessage(t("status.config_save_failed"), 5000)
                finally:
                    box.deleteLater()

            if not groups:
                menu.addAction(t("ctx.no_recent_commands")).setEnabled(False)
            item = latest_removal(history, config, cwd)
            undoable = item is not None
            if show_clear or undoable:
                menu.addSeparator()
            if undoable:
                def undo():
                    if owner._window_cwd == cwd:
                        saved = restore_command(cwd, item)
                        stale = not saved and not item.valid(read_config(), cwd)
                        if (saved or stale) and item in history:
                            history.remove(item)
                        if stale:
                            owner.statusbar.showMessage(t("ctx.undo_unavailable"), 5000)
                        refresh(saved or stale)

                menu.undo_action = menu.addAction(t("quick_launch.undo") + " (" + undo_keys + ")", undo)
                menu.undo_timer.start(max(1, math.ceil((item.expires - time.monotonic()) * 1000)))
            if show_clear:
                menu.addAction(t("ctx.clear_frequent"), clear_history)
        if not menu.actions():
            menu.addAction(t("ctx.no_recent_commands")).setEnabled(False)

    def _add_quick_command_menu(self, parent, popup_pos, title, populate,
                                add_requested, manage_requested, manage_title):
        menu = _QuickCommandMenu(t(title), parent)
        menu.addAction(t("ctx.add_command"), getattr(add_requested, "emit", add_requested))
        menu.addAction(t(manage_title), getattr(manage_requested, "emit", manage_requested))

        def prepare():
            populate(menu)
            scope = "local" if title == "ctx.local_quick_commands" else "global"
            self._fit_quick_command_menu(menu, popup_pos, scope)

        menu.aboutToShow.connect(prepare, Qt.ConnectionType.SingleShotConnection)
        parent.addMenu(menu)
        return menu

    def _populate_local_commands_menu(self, menu):
        """只列出用户配置的本地命令。Shell 由新建终端流程启动。"""
        presets = (self.local_quick_commands_provider()
                   if self.local_quick_commands_provider else [])
        self._populate_quick_command_presets(menu, presets, t("ctx.local_quick_commands"), local=True)

    def _populate_quick_command_presets(self, menu, presets, group, local=False):
        footer = next(iter(menu.actions()), None)
        ordered = sorted((p for p in presets or () if isinstance(p, dict)),
                         key=lambda preset: preset.get('pinned') is not True)
        has_commands = False
        owner, target, target_is_current = self._command_menu_target()
        if owner is not None:
            usage = project_presets(read_config(), owner._window_cwd, owner.local_presets, owner.presets)
        for preset in ordered:
            if owner is not None:
                cwd = owner._window_cwd if local else None
                command = owner._quick_command_entry(target, preset, cwd, group, target_is_current)
                if command is None:
                    continue
                ranked = usage.get(tuple(preset['commands']))
                if ranked is not None:
                    command.usage = ranked.usage
            else:
                commands = preset.get('commands')
                if not isinstance(commands, list) or not commands or not all(isinstance(c, str) for c in commands):
                    continue
                title = str(preset.get('name') or t("common.unnamed"))
                def run(preset=preset, cmds=commands.copy()):
                    if confirm_preset_run(self, preset, cmds):
                        self._execute_commands(cmds)

                command = Command(title, run,
                                  group=group, search_text="\n".join(commands),
                                  category=category_name(preset.get("category")) if local else "")
            label = f"★  {command.title}" if preset.get('pinned') is True else command.title
            action = QAction(label, menu)
            action.setProperty("pinned", preset.get("pinned") is True)
            menu.insertAction(footer, action)
            has_commands = True
            action.setData(command)
            action.triggered.connect(lambda checked=False, cmd=command: cmd.run())
        if has_commands:
            menu.insertSeparator(footer)

    @staticmethod
    def _make_quick_command_list(menu):
        # Keep scrolling inside the list instead of using QMenu's edge arrows.
        commands = _QuickCommandList(menu)
        commands.setAccessibleName(menu.title())
        commands.setMouseTracking(True)
        commands.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        commands.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        commands.setTextElideMode(Qt.TextElideMode.ElideRight)
        commands.setWordWrap(False)
        commands.setStyleSheet("""
            QListWidget {
                background: #2d2d44;
                color: #eaeaea;
                border: none;
                outline: none;
            }
            QListWidget::item { padding: 6px 12px; border-radius: 3px; }
            QListWidget::item:hover:!selected { background: #2d2d44; color: #eaeaea; }
            QListWidget::item:selected {
                background: #667eea;
                color: #ffffff;
            }
            QScrollBar:vertical { width: 10px; background: #2d2d44; }
            QScrollBar::handle:vertical {
                background: #696980;
                min-height: 24px;
                border: 2px solid #2d2d44;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover { background: #9292aa; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
        """)
        return commands

    def _fit_quick_command_menu(self, menu, popup_pos, scope="global"):
        screen = QApplication.screenAt(popup_pos) or QApplication.primaryScreen()
        available = screen.availableGeometry()
        font = menu.fontMetrics()
        width_limit = min(460, available.width() // 2)
        actions = menu.actions()
        separator = next((action for action in actions if action.isSeparator()), None)
        if separator is None:
            return
        preset_actions = actions[:actions.index(separator)]

        commands = self._make_quick_command_list(menu)
        entries = []
        labels = {}
        top_level = []
        grouped = {}
        widest = font.horizontalAdvance(menu.title())
        for action in preset_actions:
            menu.removeAction(action)
            entry = action.data()
            entries.append(entry)
            label = " ".join(action.text().splitlines())
            labels[id(entry)] = label
            if entry.category and not action.property("pinned"):
                grouped.setdefault(entry.category.casefold(), []).append(entry)
            else:
                top_level.append(entry)
                widest = max(widest, font.horizontalAdvance(label))
            # The list now owns the command entry. Discard the temporary menu action.
            action.deleteLater()

        owner = getattr(self, '_owner_window', None) or self.window()
        category_labels = {entry.category.casefold(): entry.category for entry in entries if entry.category}
        preferred = {name.casefold(): name for name in getattr(owner, "local_command_categories", [])}
        category_labels.update(preferred)
        category_order = [key for key in dict.fromkeys((*preferred, *grouped)) if key in grouped]
        if category_order:
            commands.setItemDelegate(_CommandCategoryDelegate(commands))
            widest = max(widest, max(font.horizontalAdvance(category_labels[key]) + 16
                                     for key in category_order))

        def add_command(listing, entry, show_category=False):
            label = labels[id(entry)]
            category = entry.category if show_category else ""
            if category:
                label += f"  ·  {category_labels[category.casefold()]}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, entry)
            if category or listing is not commands or font.horizontalAdvance(label) + 48 > width_limit:
                item.setToolTip(label)
            listing.addItem(item)

        def populate(query):
            if menu.activeAction() in menu.footer_actions:
                menu.setActiveAction(menu.search_action)
            commands.clear()
            if query.strip():
                for entry in matching_commands(query, entries):
                    add_command(commands, entry, show_category=True)
            else:
                for entry in top_level:
                    add_command(commands, entry)
                for key in category_order:
                    name = category_labels[key]
                    item = QListWidgetItem(name)
                    item.setData(commands.category_role, key)
                    item.setData(Qt.ItemDataRole.AccessibleTextRole, name)
                    item.setToolTip(name)
                    commands.addItem(item)
            if commands.count():
                commands.setCurrentRow(0)
            else:
                item = QListWidgetItem(t("ctx.filter_empty"))
                item.setFlags(Qt.ItemFlag.NoItemFlags)
                commands.addItem(item)

        preferences = getattr(owner, '_quick_command_search', {})
        enabled = preferences.get(scope) is True
        menu.install_search(separator, enabled)
        toggle, search, search_action = menu.search_toggle, menu.search_box, menu.search_action
        populate("")
        width, height_limits = menu.measure_controls(available, width_limit, widest)
        initial_list_height = None if category_order else commands.measured_height(max(height_limits.values()))

        def set_list_height(show_search):
            limit = height_limits[show_search]
            height = (commands.measured_height(limit) if initial_list_height is None
                      else min(initial_list_height, limit))
            if commands.minimumHeight() != height:
                commands.setFixedHeight(height)
                if menu.command_list_action is not None:
                    # QMenu caches action rectangles independently of the widget's size.
                    event = QActionEvent(QEvent.Type.ActionChanged, menu.command_list_action)
                    QCoreApplication.sendEvent(menu, event)

        cascade = None

        def refresh_list(query):
            if cascade is not None:
                cascade.reset()
            populate(query)
            if category_order:
                set_list_height(toggle.isChecked())
                menu.resize(menu.sizeHint())
                menu.fit_vertical_position()

        search.textChanged.connect(refresh_list)
        search_action.setVisible(enabled)
        search.setVisible(enabled)
        commands.setMinimumWidth(width)
        set_list_height(enabled)
        commands.setCurrentRow(0)
        scroll_action = QWidgetAction(menu)
        scroll_action.setDefaultWidget(commands)
        menu.insertAction(separator, scroll_action)
        menu.command_list = commands
        menu.command_list_action = scroll_action

        def clear_command_on_footer(action):
            if action in menu.footer_actions:
                commands.setCurrentRow(-1)

        menu.hovered.connect(clear_command_on_footer)

        def toggle_search(checked):
            preferences[scope] = checked
            owner._quick_command_search = preferences
            checkpoint = getattr(owner, '_checkpoint_workspace', None)
            if checkpoint is not None:
                checkpoint()
            search.clear()
            # Resize first so changing action visibility lays out the new list height.
            set_list_height(checked)
            search_action.setVisible(checked)
            search.setVisible(checked)
            if menu.isVisible():
                # QWidget.adjustSize() caps top-level windows at 2/3 of the screen.
                menu.resize(menu.sizeHint())
                menu.setActiveAction(None)
                (search if checked else commands).setFocus()
                if entries and not commands.selectedItems():
                    commands.setCurrentRow(0)
                menu.fit_vertical_position()

        toggle.toggled.connect(toggle_search)

        def run_command(item):
            entry = item.data(Qt.ItemDataRole.UserRole)
            if entry is not None:
                if cascade is not None:
                    cascade.reset()
                menu.close()
                menu.parentWidget().close()
                entry.run()

        def open_category(item, keyboard):
            if cascade.popup is not None and item is cascade.row:
                return
            key = item.data(commands.category_role)
            child = _CommandCategoryMenu(category_labels[key], menu)
            child.popup_bounds = menu.popup_bounds
            listing = self._make_quick_command_list(child)
            listing.setUniformItemSizes(True)
            width = 180
            for entry in grouped[key]:
                add_command(listing, entry)
                if width < width_limit:
                    width = max(width, font.horizontalAdvance(labels[id(entry)]) + 48)
            listing.setMinimumWidth(min(width_limit, width))
            item_height = listing.sizeHintForRow(0)
            listing.setFixedHeight(min(item_height * listing.count(),
                                       max(item_height, child.popup_bounds.height() - 12)))
            action = QWidgetAction(child)
            action.setDefaultWidget(listing)
            child.addAction(action)
            child.command_list = listing
            child.command_list_action = action
            listing.itemClicked.connect(run_command)
            listing.keyboard_activated.connect(run_command)
            cascade.show(item, child, keyboard)

        if category_order:
            cascade = _CommandCategoryCascade(menu, available, open_category)

        def activate(item, keyboard=False):
            if not menu.isVisible():
                return
            if item.data(commands.category_role) is not None:
                open_category(item, keyboard)
            else:
                run_command(item)

        commands.itemClicked.connect(activate)
        commands.keyboard_activated.connect(lambda item: activate(item, True))


class TerminalTabWidget(TerminalMenuMixin, QTabWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.empty_terminal_button = QPushButton(self)

    def refresh_empty_button(self, shortcut):
        label = t("terminal.new_in_current_dir")
        keys = shortcut.toString(QKeySequence.SequenceFormat.NativeText)
        self.empty_terminal_button.setText(f"{label}  ({keys})" if keys else label)
        self.empty_terminal_button.adjustSize()
        self._center_empty_button()

    def _center_empty_button(self):
        button = self.empty_terminal_button
        button.move((self.width() - button.width()) // 2,
                    (self.height() - button.height()) // 2)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._center_empty_button()

    def tabInserted(self, index):
        super().tabInserted(index)
        self.empty_terminal_button.hide()

    def tabRemoved(self, index):
        super().tabRemoved(index)
        if self.count() == 0:
            self.empty_terminal_button.show()
            self.empty_terminal_button.raise_()

    def contextMenuEvent(self, event):
        if self.count():
            super().contextMenuEvent(event)
        else:
            self._show_terminal_menu(event.globalPos(), None)
            event.accept()

    def local_quick_commands_provider(self):
        return self.window().local_presets


class TerminalMouseMixin(TerminalMenuMixin):
    """TerminalWidget 的鼠标/选区方法集合（见模块 docstring）"""

    _TUI_SELECTION_ROW_LIMIT = 20_000

    def _snapshot_tui_rows(self):
        """复制 cell 和软换行元数据；不能保留会被 TUI 原地重绘的行引用。"""
        with self._screen_lock:
            return [(dict(self.screen.buffer[r]),
                     self.screen.is_soft_wrapped(self.screen.buffer[r]))
                    for r in range(self.term_rows)]

    @staticmethod
    def _tui_row_key(row):
        return tuple((c, ch.data) for c, ch in sorted(row[0].items())
                     if ch.data.strip())

    @staticmethod
    def _codex_footer_start(rows):
        """Locate the fixed controls when Codex is displaying earlier messages."""
        badge = None
        for row in range(len(rows) - 1, -1, -1):
            cells = rows[row][0]
            if badge is None and not any(cell.data == '↓' for cell in cells.values()):
                continue
            text = ''.join(cells[c].data if c in cells else ' '
                           for c in range(max(cells, default=-1) + 1)).strip()
            if text == '↓ Back to bottom · esc':
                badge = row
            elif badge is not None:
                if text.startswith('• Waiting for background terminal'):
                    return row
                if text and not text.startswith(('└', 'Tip:')):
                    break
        return badge

    def _begin_tui_selection(self, pos=None):
        self._tui_selection = None
        if self._mouse_mode and self.screen._in_alt_screen:
            rows = self._snapshot_tui_rows()
            footer = self._codex_footer_start(rows)
            if footer is not None and pos is not None and self._pos_to_cell(pos)[0] >= footer:
                footer = None  # Allow a selection starting inside the controls themselves.
            self._tui_selection = dict(view=rows, origin=0, footer=footer, scrolled=False,
                rows=dict(enumerate(rows)), bounds=(0, self.term_rows),
                pending=0, sent=0.0, pending_changed=False,
                wheel_pos=QPoint(pos) if pos is not None else None,
                size=(self.term_rows, self.term_cols))

    def _tui_prompt_bounds(self, state, old, new, delta, lo):
        """Resolve the two body starts when scrolling across a pinned prompt."""
        if not delta or lo > 1 or old[0] == new[0]:
            return lo, lo
        # Overlap measures the later frame. Its title may still be a normal
        # transcript row in the earlier frame, even after a multi-line jump.
        earlier, later = (old, new) if delta > 0 else (new, old)
        prompt = later[0]
        if not prompt or prompt[0] != (0, '›') or prompt not in earlier[1:abs(delta) + 1]:
            return lo, lo
        earlier_lo = int(bool(earlier[0]) and earlier[0][0] == (0, '›'))
        if delta > 0:
            return (earlier_lo if lo else 0), lo
        if lo or state['bounds'][0] == 1:
            return lo, earlier_lo
        # A marker alone is not a fixed header. On reversal, compare the
        # newly exposed strip with saved rows to detect a title that moved
        # independently of the body. Preserve ordinary repeated log lines.
        if earlier_lo:
            origin = state['origin'] + delta
            for r in range(-delta):
                saved = state['rows'].get(origin + r)
                if saved is not None and self._tui_row_key(saved) != new[r]:
                    return lo, 1
        return lo, lo

    def _refresh_tui_selection(self, redraw=False):
        """将应用滚动前后的重叠行对齐，保留离屏选区，排除固定标题/输入栏。

        滚轮或已识别的页脚高度变化时才对齐，至少两条不同的非空行才认可位移；
        普通输出、动画和重复空行不应被误认为翻页。
        """
        state = self._tui_selection
        if state is None:
            return
        released = not self._is_selecting
        if released and (not redraw or not self._has_selection()):
            return
        if not self.screen._in_alt_screen or state['size'] != (self.term_rows, self.term_cols):
            if not released:
                self._interrupt_selection_drag()
            return
        old_footer = state['footer']
        if not released and not state['pending'] and not (redraw and old_footer is not None):
            return
        rows = self._snapshot_tui_rows()
        # The old and new frame may have different transcript heights. Never
        # match a command or status line in the footer against transcript text.
        footer = old_footer
        if old_footer is not None:
            detected = self._codex_footer_start(rows)
            if detected is not None:
                footer = detected
        if not released and not state['pending'] and footer == old_footer:
            return
        old = [self._tui_row_key(r) for r in state['view'][:old_footer]]
        new = [self._tui_row_key(r) for r in rows[:footer]]
        if released and old == new:
            return
        blocks = [b for b in SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
                  if b.size >= 2 and (not state['pending'] or (b.a - b.b) * state['pending'] < 0)
                  and len({k for k in old[b.a:b.a + b.size] if k}) >= 2]
        # A repeating log can make a four-line scroll look exactly like one
        # line. Only trust a displacement supported by a pair unique in both
        # views; keep the confirmed snapshot when the frames are ambiguous.
        anchors = blocks
        if any(b.a != b.b for b in blocks):
            old_pairs = list(zip(old, old[1:]))
            old_counts = Counter(old_pairs)
            new_counts = Counter(zip(new, new[1:]))
            anchors = [b for b in blocks if b.a == b.b or any(
                old_counts[pair] == new_counts[pair] == 1
                for pair in old_pairs[b.a:b.a + b.size - 1])]
        if not anchors:
            lo, hi = state['bounds']
            changed = sum(old[r] != new[r] for r in range(lo, min(hi, len(old), len(new))))
            # 少量状态/进度文字刷新不代表已经翻页，不能阻断正文坐标重试。
            # 大片文本已变但尚未对齐时继续等待，避免再滚一格丢失重叠部分。
            state['pending_changed'] = changed > max(1, min(3, (hi - lo) // 4))
            return
        block = max(anchors, key=lambda b: b.size)
        delta = block.a - block.b
        aligned = [b for b in blocks if b.a - b.b == delta]
        lo = min(min(b.a, b.b) for b in aligned)
        hi = max(max(b.a, b.b) + b.size for b in aligned)
        # Only the current overlap tells us where this frame's body starts.
        # A prompt can become pinned or leave the top mid-drag.
        if delta == 0:
            lo = state['bounds'][0]
        elif state['scrolled']:
            hi = max(hi, state['bounds'][1])
        old_lo, lo = self._tui_prompt_bounds(state, old, new, delta, lo)
        old_hi = old_footer if old_footer is not None else hi
        hi = footer if footer is not None else hi
        origin = state['origin']
        if released:
            # A final wheel reply (or trackpad momentum) can repaint Codex
            # after mouse-up. Move only the viewport mapping; the selected
            # endpoints and captured text must stay frozen for copying.
            state.update(view=rows, origin=origin + delta, bounds=(lo, hi),
                         footer=footer, pending=0, pending_changed=False)
            return
        # Keep the last complete page when accepting this frame would exceed
        # the snapshot budget. Reversing over saved rows costs no extra space.
        saved = state['rows']
        # The previous view is already saved. Trim its fixed controls once,
        # on the first actual scroll. Full-height content is a valid measured
        # viewport too, so its bounds cannot serve as an initialization flag.
        first_scroll = delta != 0 and not state['scrolled']
        origin += delta
        if len(saved) + self.term_rows > self._TUI_SELECTION_ROW_LIMIT:
            incoming = range(origin + lo, origin + hi)
            if len(saved) + sum(row not in saved for row in incoming) > self._TUI_SELECTION_ROW_LIMIT:
                self._interrupt_selection_drag()
                return
        if first_scroll:
            for r in range(self.term_rows):
                if not old_lo <= r < old_hi:
                    saved.pop(state['origin'] + r, None)
        for r in range(lo, hi):
            saved[origin + r] = rows[r]
        scrolled = state['scrolled'] or first_scroll
        bounds = (lo, hi) if scrolled else state['bounds']
        state.update(view=rows, origin=origin, bounds=bounds, footer=footer, pending=0,
                     scrolled=scrolled, pending_changed=False)
        self._update_drag_selection_after_scroll()
        if footer != old_footer and self._is_selecting and self._has_selection():
            self._update_selection_edge(self._last_mouse_pos.y())

    def _scroll_tui_selection(self, going_up, pos, notches=1):
        self._refresh_tui_selection()
        state = self._tui_selection
        if state is None or not self._is_selecting:
            return
        self._cancel_pending_click()
        now = time.monotonic()
        if state['pending']:
            if now - state['sent'] < 0.15 or state['pending_changed']:
                return  # 新页尚未对齐时不能继续发送，否则会丢失中间文本
            # 起点也可能是 Codex 的置顶用户消息（正文外）。没有检测到页面
            # 移动或大面积重绘时，换内部坐标重试；页面移动后即沿用该点。
            lo, hi = state['bounds']
            point = state['wheel_pos']
            if (not state['scrolled'] or point is None
                    or not lo <= self._pos_to_cell(point)[0] < hi):
                probe = state.get('wheel_probe', 0)
                row = (self.term_rows // 3, self.term_rows // 2,
                       self.term_rows // 4)[probe % 3]
                state['wheel_probe'] = probe + 1
                state['wheel_pos'] = QPoint(
                    int(self.PADDING + (self.term_cols // 2 + .5) * self.char_width),
                    int(self.PADDING + self._header_h + (row + .5) * self.char_height))
        state.update(pending=1 if going_up else -1, sent=now, pending_changed=False)
        # Codex 只接收正文区域内的滚轮；拖到终端边缘时坐标已落在标题、
        # 输入栏或状态栏，程序会忽略。沿用本次从正文开始选择的位置上报。
        # 每次只发一格：应用自己还会乘滚速，多格会把短视口整个跳过去。
        self._send_wheel_to_app(going_up, state['wheel_pos'] or pos, 1)

    def _auto_scroll_tick(self):
        """自动滚动定时器回调 - 支持拖动选择时跨页

        滚动速度与「鼠标拉出边缘的距离」自适应：
        - 鼠标越远离边缘（甚至超出 widget），每次 tick 滚动行数越多
        - 用户向上猛拉时立即跨大段历史，轻微靠近边缘时则慢速精细滚动
        """
        if self._cleaned_up or self._auto_scroll_timer is None:
            return
        if not self._is_selecting or self._auto_scroll_direction == 0:
            self._auto_scroll_timer.stop()
            return

        # 自适应步长：边缘 1 行/tick，越远越快
        pull = max(0, self._auto_scroll_pull)
        step = max(1, 1 + int(pull // 6))
        # 上限避免一次跨太远导致选择终点跳动失控
        step = min(step, max(self.term_rows, 8))

        if self._tui_selection is not None:
            self._scroll_tui_selection(self._auto_scroll_direction < 0,
                                       self._last_mouse_pos, step)
            self.update()
            return

        history_lines = self._get_history_count()
        max_scroll = history_lines

        if self._auto_scroll_direction < 0:
            # 向上滚动（查看历史）
            if self.scroll_offset < max_scroll:
                self.scroll_offset = min(self.scroll_offset + step, max_scroll)
                # 更新选择终点（扩展到新滚动位置的顶部）
                self._update_drag_selection_after_scroll()
                self._invalidate_render_cache()
        else:
            # 向下滚动（回到最新）
            if self.scroll_offset > 0:
                self.scroll_offset = max(self.scroll_offset - step, 0)
                # 更新选择终点（扩展到新滚动位置的底部）
                self._update_drag_selection_after_scroll()
                self._invalidate_render_cache()

    @staticmethod
    def _pointer_pixel(event):
        # A fractional Qt position belongs to the pixel containing it.
        pos = event.position()
        return QPoint(math.floor(pos.x()), math.floor(pos.y()))

    def _pos_to_cell(self, pos: QPoint) -> tuple:
        """将鼠标位置转换为终端单元格坐标 (row, col) - 返回显示区域内的相对行号"""
        x = pos.x() - self.PADDING
        y = pos.y() - self.PADDING - self._header_h

        col = max(0, min(int(x / self.char_width), self.term_cols - 1))
        row = max(0, min(int(y / self.char_height), self.term_rows - 1))

        # Painting floors each tile boundary. At a fractional boundary the
        # first painted pixel already belongs to the next cell.
        if col + 1 < self.term_cols and pos.x() >= self._col_tile(col + 1)[0]:
            col += 1
        if row + 1 < self.term_rows and pos.y() >= self._row_tile(row + 1)[0]:
            row += 1
        return (row, col)

    def _pos_to_absolute_cell(self, pos: QPoint) -> tuple:
        """将鼠标位置转换为绝对行号坐标 (absolute_row, col) - 用于跨页选择

        按下时使用已渲染的视口；拖动中使用当前视口，避免滚动后尚未
        paint 就收到下一次移动/释放事件时仍引用上一帧的位置。
        """
        display_row, col = self._pos_to_cell(pos)

        if self._tui_selection is not None:
            lo, hi = self._tui_selection['bounds']
            footer = self._tui_selection['footer']
            if footer is not None:
                hi = min(hi, footer)
            if display_row >= hi:
                col = self.term_cols - 1
            elif display_row < lo:
                col = 0
            display_row = max(lo, min(display_row, hi - 1))
            return (self._tui_selection['origin'] + display_row, col)

        display_start = (self._get_display_info()[2] if self._is_selecting
                         else self._rendered_display_start)
        absolute_row = display_start + display_row

        return (absolute_row, col)

    def _cancel_pending_click(self):
        self._click_origin = None
        self._pressed_url = None
        self._click_count = 0

    def _update_drag_selection_after_scroll(self):
        """视口滚动时，拖动终点跟随鼠标，已完成选区保持原来的文本坐标。"""
        if self._is_selecting and self._last_mouse_pos is not None:
            self._cancel_pending_click()
            self._selection_end = self._pos_to_absolute_cell(self._last_mouse_pos)

    def _absolute_to_display_row(self, absolute_row: int) -> int:
        """将绝对行号转换为显示区域内的相对行号，如果不在显示区域则返回 -1"""
        display_start = self._rendered_display_start
        display_end = display_start + self.term_rows

        if display_start <= absolute_row < display_end:
            return absolute_row - display_start
        return -1

    def _mouse_fwd(self, force_local_selection):
        """当前是否应把鼠标点击/拖动转发给程序。

        需同时满足：程序开启了鼠标上报、未强制本地选择、且用户打开了「点击转发」
        开关。开关默认关闭，避免在 Claude Code 选项菜单里误点触发。滚轮上报走单独
        路径，不受此开关影响。
        """
        return (self._mouse_mode and not force_local_selection
                and self._mouse_click_forward_enabled)

    def set_output_marker_enabled(self, enabled):
        self.output_marker_enabled = enabled
        owner = getattr(self, '_owner_window', None)
        if owner is not None:
            owner._set_nav_output(self, self._had_output_activity)

    def add_output_marker_action(self, menu, label=None):
        marker = menu.addAction(label or t("ctx.terminal_output_marker"))
        marker.setCheckable(True)
        marker.setChecked(self.output_marker_enabled)

        def toggle_marker(enabled):
            self.set_output_marker_enabled(enabled)
            owner = getattr(self, '_owner_window', None)
            if owner is not None:
                owner._checkpoint_workspace()

        marker.triggered.connect(toggle_marker)

    def add_independent_font_size_action(self, menu, label=None):
        action = menu.addAction(label or t('ctx.independent_font_size'))
        action.setCheckable(True)
        action.setChecked(self.independent_font_size)
        action.triggered.connect(self.set_independent_font_size)

    def set_mouse_click_forward_enabled(self, enabled: bool):
        """设置是否把鼠标点击转发给开启鼠标上报的 TUI 程序（默认关闭）。"""
        self._mouse_click_forward_enabled = bool(enabled)

    def _send_mouse_event(self, event: QMouseEvent, event_type: str):
        """发送鼠标事件到终端程序（SGR 1006 格式）"""
        if self._backend is None:
            return

        row, col = self._pos_to_cell(self._pointer_pixel(event))
        # SGR 格式: \x1b[<Cb;Cx;CyM (按下) 或 \x1b[<Cb;Cx;Cym (释放)
        # Cb: 按钮编码 (0=左键, 1=中键, 2=右键, 32=移动, 64=滚轮上, 65=滚轮下)
        moving = event_type == 'move'
        held = event.buttons() if moving else event.button()
        for code, qt_button in enumerate((Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton,
                                          Qt.MouseButton.RightButton)):
            if held & qt_button:
                button = code + (32 if moving else 0)
                break
        else:
            return

        suffix = 'M' if event_type in ('press', 'move') else 'm'
        # 坐标是1-based
        seq = f'\x1b[<{button};{col + 1};{row + 1}{suffix}'
        self._write_ordered_input(seq.encode())

    def _send_wheel_to_app(self, going_up: bool, pos: QPoint, notches: int):
        """鼠标模式下把滚轮转发给程序（SGR 1006：64=上滚 / 65=下滚，按下用 M）。

        全屏 TUI（Claude Code / vim / less / tmux 等）切到备用屏幕后没有本地
        scrollback，滚轮必须交给程序让它滚自己的内容，否则会落空、看起来"无法
        回看历史"。按滚动格数发送多次，使程序滚动量与用户滚轮一致。
        """
        if self._backend is None:
            return
        row, col = self._pos_to_cell(pos)
        button = 64 if going_up else 65
        seq = f'\x1b[<{button};{col + 1};{row + 1}M'
        self._write_ordered_input(seq.encode() * max(1, notches))

    def mousePressEvent(self, event: QMouseEvent):
        """鼠标按下 - 开始选择，支持双击选词、三击选行、Cmd+点击URL

        重要：按住 Shift 键可以强制使用本地选择模式（绕过程序的鼠标捕获）
        选择坐标使用绝对行号，支持跨页选择。
        鼠标模式下，单击仍然使用本地光标定位（通过方向键），
        拖动选择和其他鼠标事件则正常转发给程序。
        """
        if self._cleaned_up:
            return
        pos = self._pointer_pixel(event)
        import time
        self.setFocus(Qt.FocusReason.MouseFocusReason)

        # Shift 键或回滚历史时强制使用本地选择模式（绕过鼠标模式）
        force_local_selection = (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or self.scroll_offset > 0

        if event.button() == Qt.MouseButton.LeftButton:
            self._ignore_left_release = False
            self._click_origin = pos
            if self._tui_selection and (not self.screen._in_alt_screen
                    or self._tui_selection['size'] != (self.term_rows, self.term_cols)):
                self._clear_selection()
            self._pressed_url = None
            url = self._link_at_pointer(pos, event.modifiers())
            if url:
                self._pressed_url = (pos, url)
            self._refresh_tui_selection()
            if not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                    and self._has_selection()):
                self._begin_tui_selection(pos)
            self._last_mouse_pos = pos
            current_time = time.time()
            cell = self._pos_to_cell(pos)  # 相对坐标，用于点击检测
            abs_cell = self._pos_to_absolute_cell(pos)  # 绝对坐标，用于选择
            # 每次按下先复位 Shift 扩展状态（仅下面的扩展分支会重新置位）
            self._shift_extend_click = False
            self._shift_extend_pending = False

            # 检测多击
            if (not url and self._last_click_pos and
                self._last_click_pos == cell and
                current_time - self._last_click_time < self._double_click_interval):
                self._click_count += 1
            else:
                self._click_count = 1

            self._last_click_time = current_time
            self._last_click_pos = cell

            if self._click_count == 2:
                # 双击：选「宽」词——整条路径/URL（只在空格处截断）
                if self._mouse_fwd(force_local_selection):
                    self._send_mouse_event(event, 'press')
                self._select_word_at(abs_cell)
            elif self._click_count >= 3:
                # 三击：选「窄」词——只取 / @ . : - ~ 之间的一段（如 huangqiliang）
                if self._mouse_fwd(force_local_selection):
                    self._send_mouse_event(event, 'press')
                self._select_word_at(abs_cell, self._WORD_CHARS_NARROW)
                self._click_count = 0  # 重置
            elif (event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                  and self._selection_start is not None
                  and not self._select_all_mode):
                # Shift+按下且已有选区：先暂定为「扩展」——保留旧锚点 _selection_start，
                # 把终点移到此处。支持「先选中一段 → 滚动若干页 → 按住 Shift 点击新位置
                # → 中间整段连选」。但若紧接着发生拖动，说明是 Shift+拖动 → 由 mouseMove
                # 改为从按下点新建选区，保留「按住 Shift 在鼠标模式程序里本地框选」的用法。
                self._shift_press_cell = abs_cell
                self._selection_end = abs_cell
                self._is_selecting = True
                self._shift_extend_click = True
                self._shift_extend_pending = True
                self._mouse_mode_click = self._mouse_fwd(force_local_selection)
            else:
                # 单击开始选择 - 使用绝对坐标
                # 即使鼠标模式启用，也记录按下位置用于后续的单击光标定位
                self._selection_start = abs_cell
                self._selection_end = abs_cell
                self._is_selecting = True
                self._select_all_mode = False  # 清除全选模式
                # 记录是否处于鼠标模式，用于 release 时决定是否也转发事件
                self._mouse_mode_click = self._mouse_fwd(force_local_selection)

            self.update()
        elif self._mouse_fwd(force_local_selection):
            # 非左键在鼠标模式下转发给程序
            self._send_mouse_event(event, 'press')
        # 接受事件，确保 Qt 将后续的 mouseReleaseEvent 发送给本控件
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        """鼠标移动 - 更新选择区域（使用绝对坐标），支持拖动时自动滚动"""
        if self._cleaned_up:
            return
        pos = self._pointer_pixel(event)
        if self._is_selecting and not event.buttons() & Qt.MouseButton.LeftButton:
            self._interrupt_selection_drag()
        if self._ignore_left_release and event.buttons() & Qt.MouseButton.LeftButton:
            event.accept()
            return
        if (self._click_origin is not None and event.buttons() & Qt.MouseButton.LeftButton
                and (pos - self._click_origin).manhattanLength() >= QApplication.startDragDistance()):
            self._cancel_pending_click()
        # 显式链接直接显示手型；纯文本 URL 仍需修饰键。
        if not event.buttons():
            hovering_url = bool(self._link_at_pointer(pos, event.modifiers()))
            if hovering_url != self._hover_cursor_on:
                self._hover_cursor_on = hovering_url
                self.setCursor(
                    Qt.CursorShape.PointingHandCursor if hovering_url
                    else Qt.CursorShape.IBeamCursor
                )

        # Shift 键或回滚历史时强制使用本地选择模式
        force_local_selection = (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or self.scroll_offset > 0

        # 如果鼠标模式启用且没有强制本地选择，且正在拖动（按住按钮）
        # 但如果 _is_selecting 为 True（左键单击流程），继续本地选择而不转发
        if self._mouse_fwd(force_local_selection) and event.buttons() and not self._is_selecting:
            self._send_mouse_event(event, 'move')
            return

        if self._is_selecting:
            self._refresh_tui_selection()
            if not self._is_selecting:
                return
            self._last_mouse_pos = pos
            cur = self._pos_to_absolute_cell(pos)
            # Shift+按下后发生真正的拖动 → 是 Shift+拖动而非 Shift+点击 → 从按下点
            # 新建选区（不再扩展旧锚点），保留鼠标模式程序里的本地框选用法。
            if self._shift_extend_pending and cur != self._shift_press_cell:
                self._selection_start = self._shift_press_cell
                self._shift_extend_pending = False
                self._shift_extend_click = False
                self._select_all_mode = False
            self._selection_end = cur

            self._update_selection_edge(pos.y())
            self.update()
        super().mouseMoveEvent(event)

    def _update_selection_edge(self, y):
        # 检测是否需要自动滚动（鼠标在边缘区域）— 拉得越远滚得越快
        edge_zone = 24  # 进入边缘的阈值（像素）
        bottom_row = self.term_rows
        if self._tui_selection is not None:
            state = self._tui_selection
            bottom_row = state['bounds'][1]
            if state['footer'] is not None:
                bottom_row = min(bottom_row, state['footer'])
        widget_height = self.PADDING + self._header_h + bottom_row * self.char_height

        top_edge = self.PADDING + self._header_h + edge_zone
        if y < top_edge:
            # 鼠标在顶部边缘 / 已拉出 widget 上方 - 向上滚动（查看历史）
            self._auto_scroll_direction = -1
            self._auto_scroll_pull = top_edge - y
            if not self._auto_scroll_timer.isActive():
                self._auto_scroll_timer.start(30)  # 间隔更小，反馈更跟手
        elif y > widget_height - edge_zone:
            # 鼠标在底部边缘 / 已拉出 widget 下方 - 向下滚动（回到最新）
            self._auto_scroll_direction = 1
            self._auto_scroll_pull = y - (widget_height - edge_zone)
            if not self._auto_scroll_timer.isActive():
                self._auto_scroll_timer.start(30)
        else:
            # 不在边缘，停止自动滚动
            self._auto_scroll_direction = 0
            self._auto_scroll_pull = 0
            self._auto_scroll_timer.stop()

    def mouseReleaseEvent(self, event: QMouseEvent):
        """鼠标释放 - 完成选择或移动光标"""
        if self._cleaned_up:
            return
        pos = self._pointer_pixel(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self._auto_scroll_timer.stop()
            self._auto_scroll_direction = 0
            self._auto_scroll_pull = 0
            if self._ignore_left_release:
                self._ignore_left_release = False
                event.accept()
                return
            if (self._click_origin is not None and
                    (pos - self._click_origin).manhattanLength() >= QApplication.startDragDistance()):
                self._cancel_pending_click()
            pressed, self._pressed_url = self._pressed_url, None
            if pressed:
                start, url = pressed
                if (pos - start).manhattanLength() < QApplication.startDragDistance():
                    same_target = self._link_at_pointer(pos, event.modifiers()) == url
                    self._clear_selection()
                    self._mouse_mode_click = False
                    self._click_count = 0
                    if same_target:
                        self._open_url(url)
                    event.accept()
                    return

        # Shift 键或回滚历史时强制使用本地选择模式
        force_local_selection = (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) or self.scroll_offset > 0

        # 如果鼠标模式启用且没有强制本地选择，且不在本地选择流程中
        if self._mouse_fwd(force_local_selection) and (
                event.button() != Qt.MouseButton.LeftButton or not self._is_selecting):
            self._send_mouse_event(event, 'release')
            return

        if event.button() == Qt.MouseButton.LeftButton and self._is_selecting:
            self._refresh_tui_selection(redraw=True)
            if not self._is_selecting:
                return
            self._selection_end = self._pos_to_absolute_cell(pos)
            self._is_selecting = False

            # 检查是否是单击（没有拖动选择）
            # 使用容差判断：如果起止位置在同一行且列差距 ≤ 1，视为单击
            start_row, start_col = self._selection_start
            end_row, end_col = self._selection_end
            # Shift+点击扩展：起点是远处的锚点而非本次按下点，is_click 的"无拖动"判定
            # 不适用，且用户本就是要扩展选区——不要当成单击去清掉选区/移光标。
            is_click = (self._click_origin is not None and not self._shift_extend_click
                        and start_row == end_row and abs(start_col - end_col) <= 1)
            if is_click:
                if self._mouse_mode_click:
                    # 程序启用了鼠标上报模式（mouse mode）：把这次单击作为
                    # press+release 转发给程序，让 TUI 里的可点击界面能响应点击
                    # ——例如 Claude Code 的选项菜单、lazygit、fzf、htop 等。
                    # 否则单击会被吞掉（既不转发、又错发方向键），表现为“点了选项
                    # 没反应、菜单还被打乱”。本地行编辑光标定位只适用于未开鼠标
                    # 模式的普通 shell / REPL。
                    self._send_mouse_event(event, 'press')
                    self._send_mouse_event(event, 'release')
                elif not self._mouse_mode:
                    # 非鼠标模式 - 尝试移动光标到点击位置（使用相对坐标）。
                    # 注意 _move_cursor_to_click 内部还会按"焦点上报/备用屏幕"
                    # 再拦一道：Claude Code 默认不开鼠标上报，走的正是这个分支。
                    display_cell = self._pos_to_cell(pos)
                    self._move_cursor_to_click(display_cell)
                # 程序开了鼠标上报、但「点击转发」开关关着：什么都别发。
                # 清除选择状态
                self._selection_start = None
                self._selection_end = None

            self._mouse_mode_click = False
            self.update()
        super().mouseReleaseEvent(event)

    def _click_cursor_move_blocked(self) -> bool:
        """前台程序是全屏 TUI 时，单击绝不能往它里面灌方向键。

        Claude Code（Ink）默认**不开**鼠标上报，所以 _mouse_mode 那道闸拦不住它；
        它开的是焦点上报（\x1b[?1004h）。以前点在它光标所在行（提问框里恰好是
        当前选中项那一行——用户最想点的地方）就连发一串 \x1b[C：PTY 读端并不保证
        一次 write 一次读到，Claude Code 一旦先读到孤零零的 ESC、随后 ~50ms 内没
        等来余下字节，就按 Esc 键处理——提问框直接 "User declined to answer
        questions"。方向键对它本就没意义，开了焦点上报或进了备用屏幕（less/vim
        不开鼠标时）一律不发。
        """
        if getattr(self, '_focus_report_mode', False):
            return True
        return bool(getattr(getattr(self, 'screen', None), '_in_alt_screen', False))

    def _move_cursor_to_click(self, click_pos: tuple):
        """通过发送方向键移动光标到点击位置

        仅当点击在光标所在行时生效。
        支持 Python REPL 等交互式程序中的光标定位。
        """
        if not click_pos or self._backend is None:
            return
        if (getattr(self, '_native_paste_process', None) is not None
                or getattr(self, '_native_paste_queue', None)):
            # 粘贴尚未回显，不能根据旧光标位置推算并注入方向键。
            return
        if self._click_cursor_move_blocked():
            return

        # _pos_to_cell 返回 (row, col) 格式
        click_row, click_col = click_pos
        cursor_col = self.screen.cursor.x
        cursor_row = self.screen.cursor.y

        # 只有点击在光标所在行才移动
        if click_row != cursor_row:
            return

        # 获取当前行内容，确定可编辑区域的起始位置（跳过提示符）
        # 例如 Python REPL 的 ">>> " 或 "... "
        line = self.screen.display[cursor_row]
        # 找到行中最后一个不可编辑的位置（光标不应移动到提示符区域之前）
        # 通过使用 Home 键的位置来限制：光标不能移到比提示符末尾更左的位置
        # 简单方法：限制 click_col 不小于提示符后的第一个位置
        # 检测常见提示符模式
        prompt_end = 0
        stripped = line.rstrip()
        for prefix in ['>>> ', '... ', '$ ', '% ', '# ', '> ', '→ ']:
            if stripped.startswith(prefix):
                prompt_end = len(prefix)
                break

        # 确保点击位置不在提示符区域内
        if click_col < prompt_end:
            click_col = prompt_end

        # 计算需要移动的距离
        diff = click_col - cursor_col

        if diff == 0:
            return

        # 发送方向键（根据 DECCKM 模式选择正确的转义序列）。整串一次写出：
        # 逐条写会被程序按块读到半截序列，孤零零的 ESC 会被当成 Escape 键。
        right_key = b'\x1bOC' if self.screen._decckm else b'\x1b[C'
        left_key = b'\x1bOD' if self.screen._decckm else b'\x1b[D'
        seq = right_key * diff if diff > 0 else left_key * (-diff)
        self._write_to_backend(seq)

    def contextMenuEvent(self, event):
        """右键菜单"""
        # A moved terminal belongs to its current top-level window. The menu's
        # event loop handles activation without draining unrelated work first.
        window = self.window()
        if window and not window.isActiveWindow():
            window.raise_()
            window.activateWindow()

        # 确保当前终端获得焦点，使其成为活动终端
        self.setFocus()

        self._show_terminal_menu(event.globalPos(), self)

    def _has_selection(self) -> bool:
        """检查是否有选中的内容"""
        if self._select_all_mode:
            return True
        if self._selection_start is None or self._selection_end is None:
            return False
        return self._selection_start != self._selection_end

    def _get_selection_range(self) -> tuple:
        """获取选择范围（绝对坐标，确保 start <= end）"""
        if not self._has_selection():
            return None, None

        start = self._selection_start
        end = self._selection_end

        # 确保 start 在 end 之前
        if (start[0] > end[0]) or (start[0] == end[0] and start[1] > end[1]):
            start, end = end, start

        return start, end

    def _get_visible_selection_range(self) -> tuple:
        """获取当前显示区域内可见的选择范围（用于绘制高亮）

        返回 (start_display_row, start_col, end_display_row, end_col) 或 None
        """
        if not self._has_selection() or self._select_all_mode:
            return None

        start, end = self._get_selection_range()
        if start is None:
            return None

        abs_start_row, start_col = start
        abs_end_row, end_col = end

        # 使用渲染时记录的 display_start，确保高亮位置与内容一致
        display_start = self._rendered_display_start
        display_end = display_start + self.term_rows

        # 检查选择是否与显示区域重叠
        if abs_end_row < display_start or abs_start_row >= display_end:
            return None  # 选择完全在显示区域外

        # 计算可见部分的显示行号
        visible_start_row = max(0, abs_start_row - display_start)
        visible_end_row = min(self.term_rows - 1, abs_end_row - display_start)

        # 调整列范围
        visible_start_col = start_col if abs_start_row >= display_start else 0
        visible_end_col = end_col if abs_end_row < display_end else self.term_cols - 1

        return (visible_start_row, visible_start_col, visible_end_row, visible_end_col)

    def _get_selected_text(self) -> str:
        """获取选中的文本（自持锁，可安全并发于读取线程 feed）。

        _screen_lock 是 RLock：内部再调 _get_all_content / _get_history_top
        会重入同一把锁，安全。读 live screen.buffer 全程持锁，避免
        "dict changed size during iteration"。
        """
        with self._screen_lock:
            self._refresh_tui_selection()
            return self._get_selected_text_locked()

    def _get_selected_text_locked(self) -> str:
        """获取选中的文本（使用绝对行号，支持跨页选择）。调用方需持 _screen_lock。"""
        from terminal_widget import merge_extracted_lines  # 延迟引用：拼接逻辑刻意留在 widget 侧
        # 如果是全选模式，返回所有内容（包括历史记录）
        if self._select_all_mode:
            return self._get_all_content()

        start, end = self._get_selection_range()
        if start is None:
            return ""

        # start_row 和 end_row 现在是绝对行号
        start_row, start_col = start
        end_row, end_col = end

        # 直接引用历史记录（不复制）
        history = self._get_history_top()
        history_count = len(history)
        total_lines = history_count + self.term_rows
        term_cols = self._tui_selection['size'][1] if self._tui_selection else self.term_cols

        # 每行收集: (line_text, is_soft, last_content_col, spaceless, can_heuristic)
        # last_content_col: 整行最后一个非空格字符的列结尾位置（用于判断行是否"填满到行尾"）
        # spaceless: 整行内容是否「无内部空格」（单一连续 token，如 URL/路径/哈希）
        # can_heuristic: 是否允许对该行启用应用层软换行启发式（仅当选择覆盖整行宽度时）
        rows = []

        # 直接使用绝对行号遍历
        for abs_row in range(start_row, end_row + 1):
            if self._tui_selection is not None:
                saved = self._tui_selection['rows'].get(abs_row)
                if saved is None:
                    continue
                buffer_line, saved_soft = saved
            elif abs_row >= total_lines:
                break

            # 直接索引访问，避免创建完整列表
            elif abs_row < history_count:
                buffer_line = history[abs_row]
            else:
                buffer_row = abs_row - history_count
                if 0 <= buffer_row < self.term_rows:
                    buffer_line = self.screen.buffer[buffer_row]
                else:
                    continue

            # 确定该行的列范围
            col_start = start_col if abs_row == start_row else 0
            col_end = end_col if abs_row == end_row else term_cols - 1

            # 使用与 _get_all_content 一致的逻辑提取行内容
            # 跳过宽字符的第二列（空占位符）
            chars = []
            col = 0
            while col < term_cols:
                try:
                    # A snapshot is a sparse dict. Cursor positioning leaves
                    # blank cells that still occupy columns in copied text.
                    char = buffer_line.get(col, ' ')
                    char_data = getattr(char, 'data', None)
                    if char_data is None:
                        char_data = char if isinstance(char, str) else ' '

                    if char_data:
                        chars.append((col, char_data))
                        # 如果是宽字符，跳过下一列（占位符）
                        if self._is_wide_char(char_data):
                            col += 2
                        else:
                            col += 1
                    else:
                        # 空字符可能是宽字符的第二列，跳过
                        col += 1
                except (KeyError, IndexError, TypeError):
                    col += 1

            # 提取选中范围的字符
            selected_chars = []
            for col, char_data in chars:
                if col_start <= col <= col_end:
                    selected_chars.append(char_data)
                # 宽字符占用两列，如果选择范围包含第二列也应该包含该字符
                elif col < col_start and self._is_wide_char(char_data) and col + 1 >= col_start:
                    selected_chars.append(char_data)

            # 行级元数据（基于整行而非选区，用于换行类型判断）
            last_content_col = -1
            for c_col, c_ch in chars:
                if c_ch != ' ':
                    last_content_col = c_col + (1 if self._is_wide_char(c_ch) else 0)

            # 整行内容是否「无内部空格」（单一连续 token，如 URL/路径/哈希）
            core = ''.join(c for _, c in chars).strip()
            spaceless = bool(core) and (' ' not in core)

            is_soft = (saved_soft if self._tui_selection is not None
                       else self.screen.is_soft_wrapped(buffer_line))
            can_heuristic = (col_start == 0 and col_end == term_cols - 1)

            if is_soft:
                # 终端软换行：保留所有字符（包括尾部空格，它们是真实内容）
                line_text = ''.join(selected_chars)
                # 行尾「空洞」（缺失格而非显式空格）是宽字符折行痕迹，不是内容
                try:
                    if (line_text.endswith(' ') and col_end >= term_cols - 1
                            and (term_cols - 1) not in buffer_line):
                        line_text = line_text[:-1]
                except TypeError:  # 非 dict 行对象
                    pass
            else:
                line_text = ''.join(selected_chars).rstrip()

            rows.append((line_text, is_soft, last_content_col, spaceless, can_heuristic))

        # 软换行/应用层折行启发式合并（与 _get_all_content 共用同一纯函数）。
        # Windows(ConPTY) 下软换行行的尾部空格是重绘填充、不可信，拼接前剥掉
        return merge_extracted_lines(rows, term_cols,
                                     strip_soft_trailing=(sys.platform == 'win32'))

    def _copy_selection_to_clipboard(self):
        """复制选中内容到剪贴板"""
        if self._has_selection():
            # _get_selected_text 自持 _screen_lock，可安全并发于读取线程 feed
            text = self._get_selected_text()
            # 兜底再去一次尾部空白：软换行行会保留尾部空格，整段末尾的空白
            # 没有意义且会污染剪贴板（复制登录 URL / 授权码时末尾多空格会导致粘贴失效）
            text = text.rstrip()
            # TUI 应用（如 Claude Code/Ink）用 U+00A0 不换行空格做布局缩进，
            # 粘贴进 shell/代码会引发肉眼不可见的报错，复制时归一化为普通空格
            text = text.replace('\xa0', ' ')
            if text:
                clipboard = QApplication.clipboard()
                clipboard.setText(text)
            return
        # 未建立选区时才执行整屏复制。
        self._copy_to_clipboard()

    def _select_all(self):
        """全选当前屏幕（使用绝对坐标）"""
        # 使用渲染时记录的 display_start，确保与显示内容一致
        self._tui_selection = None
        display_start = self._rendered_display_start
        display_end = display_start + self.term_rows - 1

        self._selection_start = (display_start, 0)
        self._selection_end = (display_end, self.term_cols - 1)
        self.update()

    def _select_all_content(self):
        """全选所有内容（包括历史记录）"""
        # 启用全选模式
        self._tui_selection = None
        self._select_all_mode = True
        # 设置选择范围为所有内容的绝对坐标范围
        history_count = self._get_history_count()
        total_lines = history_count + self.term_rows
        self._selection_start = (0, 0)
        self._selection_end = (total_lines - 1, self.term_cols - 1)
        self.update()

    def _get_all_content(self) -> str:
        """获取所有内容（历史记录 + 当前屏幕，自持锁）。

        _screen_lock 是 RLock，重入安全；读 live screen.buffer 全程持锁，
        避免与读取线程 feed 并发导致 "dict changed size during iteration"。
        """
        with self._screen_lock:
            return self._get_all_content_locked()

    def _get_all_content_locked(self) -> str:
        """获取所有内容（历史记录 + 当前屏幕）- 优化版本。调用方需持 _screen_lock。"""
        from terminal_widget import merge_extracted_lines  # 延迟引用：拼接逻辑刻意留在 widget 侧
        columns = self.screen.columns
        is_wide = self._is_wide_char
        screen = self.screen

        def extract_line(buffer_line):
            """提取行内容，返回 (text, is_soft, last_content_col, spaceless, can_heuristic)
            最终换行类型在 merge_extracted_lines 的 look-ahead 阶段决定。
            """
            chars_with_col = []  # (col, char_data)
            char_list = []
            col = 0
            while col < columns:
                try:
                    char = buffer_line[col]
                    char_data = getattr(char, 'data', None)
                    if char_data is None:
                        char_data = char if isinstance(char, str) else ' '

                    if char_data:
                        chars_with_col.append((col, char_data))
                        char_list.append(char_data)
                        if is_wide(char_data):
                            col += 2
                        else:
                            col += 1
                    else:
                        col += 1
                except (KeyError, IndexError, TypeError):
                    col += 1

            # 行级元数据
            last_content_col = -1
            for c_col, c_ch in chars_with_col:
                if c_ch != ' ':
                    last_content_col = c_col + (1 if is_wide(c_ch) else 0)

            # 整行内容是否「无内部空格」（单一连续 token，如 URL/路径/哈希）
            core = ''.join(char_list).strip()
            spaceless = bool(core) and (' ' not in core)

            is_soft = screen.is_soft_wrapped(buffer_line)
            if is_soft:
                text = ''.join(char_list)  # 终端软换行：保留尾部空格
                # 软换行行行尾的「空洞」（缺失格而非显式空格）是宽字符放不下
                # 整体折到下一行留下的痕迹，不是内容 —— 读出来的默认空格要去掉
                try:
                    if text.endswith(' ') and (columns - 1) not in buffer_line:
                        text = text[:-1]
                except TypeError:  # 非 dict 行对象
                    pass
            else:
                text = ''.join(char_list).rstrip()

            # 全量内容提取始终覆盖整行宽度 → can_heuristic 恒为 True
            return text, is_soft, last_content_col, spaceless, True

        # 收集所有行
        line_data = []

        history_top = self._get_history_top()
        if history_top:
            line_data.extend(extract_line(hl) for hl in history_top)

        buffer = screen.buffer
        for row in range(self.term_rows):
            line_data.append(extract_line(buffer[row]))

        # 移除末尾空行
        while line_data and not line_data[-1][0]:
            line_data.pop()

        # 软换行/应用层折行启发式合并（与 _get_selected_text 共用同一纯函数）。
        # Windows(ConPTY) 下软换行行的尾部空格是重绘填充、不可信，拼接前剥掉
        return merge_extracted_lines(line_data, columns,
                                     strip_soft_trailing=(sys.platform == 'win32'))

    def _interrupt_selection_drag(self):
        """Finish at the last confirmed cell when Qt loses the drag or the grid changes."""
        self._ignore_left_release = True
        self._pressed_url = None
        self._mouse_mode_click = False
        self._click_count = 0
        self._is_selecting = False
        self._auto_scroll_direction = self._auto_scroll_pull = 0
        self._auto_scroll_timer.stop()
        if not self._has_selection():
            self._clear_selection()
        self.update()

    def _clear_selection(self):
        """清除选择"""
        self._pressed_url = None
        self._tui_selection = None
        self._is_selecting = False
        self._auto_scroll_direction = 0
        self._auto_scroll_pull = 0
        self._auto_scroll_timer.stop()
        self._selection_start = None
        self._selection_end = None
        self._select_all_mode = False
        self.update()

    def _copy_to_clipboard(self):
        """复制终端内容到剪贴板（复制当前可见区域的内容）"""
        content = self._get_visible_content()
        if content.strip():
            clipboard = QApplication.clipboard()
            # 与选区复制一致：NBSP 归一化为普通空格
            clipboard.setText(content.replace('\xa0', ' '))

    # ==================== 双击选词、三击选行 ====================

    def _row_count_total(self) -> int:
        """历史 + 当前屏幕的总行数（绝对行号上界）。"""
        return len(self._get_history_top()) + self.term_rows

    def _is_row_soft_wrapped(self, abs_row: int) -> bool:
        """该绝对行是否被软换行（内容续接到下一可见行，中间没有真实换行符）。

        长路径/长命令超过终端宽度时会被 pyte 自动折行并打上软换行标记；
        双击选词/选行需要据此把选区跨过这些视觉换行，才能选中完整的单行。
        """
        history = self._get_history_top()
        history_count = len(history)
        if abs_row < 0:
            return False
        if abs_row < history_count:
            buffer_line = history[abs_row]
        else:
            buffer_row = abs_row - history_count
            if 0 <= buffer_row < self.term_rows:
                buffer_line = self.screen.buffer[buffer_row]
            else:
                return False
        try:
            return bool(self.screen.is_soft_wrapped(buffer_line))
        except Exception:
            return False

    @_history_gesture
    def _local_wrap_width(self, abs_row: int) -> int:
        """估算 abs_row 所在「连续非空、非软换行行块」的应用层折行宽度（块内最大内容列+1）。

        像 Claude Code(Ink) 这类 TUI 会在盒子/边距内按比终端更窄的宽度折行，被折断的续行
        填满的是这个折行宽度而非终端右边缘。用块内最大内容宽度来估算它，从而正确识别续行。
        """
        total = self._row_count_total()

        def content_last_col(r):
            return len(self._get_line_text(r, cell_aligned=True).rstrip()) - 1

        lo = abs_row
        # 向上扩展到块首（上一行非空、非软换行）
        while lo - 1 >= 0 and abs_row - lo < 80:
            if self._is_row_soft_wrapped(lo - 1) or content_last_col(lo - 1) < 0:
                break
            lo -= 1
        hi = abs_row
        # 向下扩展到块尾（本行非软换行且下一行非空）
        while hi + 1 < total and hi - abs_row < 80:
            if self._is_row_soft_wrapped(hi) or content_last_col(hi + 1) < 0:
                break
            hi += 1
        return max((content_last_col(r) for r in range(lo, hi + 1)), default=-1) + 1

    def _row_fills_to_edge(self, abs_row: int) -> bool:
        """该绝对行是否是「被宽度折断的长 token 续行」（如 Claude Code 窄窗口下的 URL）。

        判定：行内容无内部空格（单一连续 token），且填满到本行块的应用层折行宽度。
        双击/选词时据此把选区跨过这些硬折行，才能选中完整的 URL。
        """
        text = self._get_line_text(abs_row, cell_aligned=True)
        core = text.strip()
        if not core or ' ' in core:
            return False  # 空行或含内部空格（散文）→ 不是单一长 token
        last_col = len(text.rstrip()) - 1
        threshold_low = max(8, int(self.term_cols * 0.40))
        if last_col < threshold_low:
            return False
        wrap_width = self._local_wrap_width(abs_row)
        return last_col >= wrap_width - 2

    # 双击用的「宽」单词字符集：纳入路径/URL 常见字符（/ . : ~ @ % + = , - 以及查询串 ? & # ;），
    # 这样双击一条完整路径或 URL 能整体选中，而不是停在第一个 / . 或 ? 处。
    _WORD_CHARS_WIDE = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./:~@%+=,?&#;')

    # 三击用的「窄」单词字符集：只含字母数字和下划线，遇到 / @ . : - ~ 等分隔符即截断，
    # 所以三击 /home/huangqiliang 或 huangqiliang@host 只选中其中一个 huangqiliang。
    _WORD_CHARS_NARROW = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_')

    @staticmethod
    def _word_cell_mask(line_text: str, word_chars: set) -> list:
        """逐 cell 判定是否属于「单词」（供 _select_word_at 用）。

        - ASCII 按 word_chars 集合；
        - 非 ASCII 的字母/数字（中日韩、带音标的拉丁字母等）一律算词，
          否则双击 images_容器空满_20260907.zip 只能选到 _20260907.zip；
        - 宽字符占两格，第二格在 _get_line_text 里是空格占位：紧跟在
          「属于词的宽字符」后面的那个空格算它的一部分，不然每个中文字
          之后都会断词。全角标点（，。、）是宽字符但不算词，其占位格也不算。
        """
        mask = []
        prev_word_wide = False
        for ch in line_text:
            if ch in word_chars:
                is_word, wide = True, False
            elif ch == ' ':
                is_word, wide = prev_word_wide, False
            elif ord(ch) > 127:
                is_word = unicodedata.category(ch)[0] in ('L', 'N')
                wide = unicodedata.east_asian_width(ch) in ('F', 'W')
            else:
                is_word, wide = False, False
            mask.append(is_word)
            prev_word_wide = is_word and wide
        return mask

    @_history_gesture
    def _select_word_at(self, cell: tuple, word_chars: set = None):
        """选中指定位置的单词。

        word_chars 决定单词边界：默认用「宽」集（双击，整条路径/URL），传入
        _WORD_CHARS_NARROW 则按「窄」集（三击，只选 / @ . 之间的一段）。

        若单词因终端宽度被自动折行（中间无真实换行符）而跨越多个可见行，
        则连续选中完整单词，避免只复制到折行处的一半。复制时
        _get_selected_text 会把软换行行无缝拼接，得到完整字符串。
        """
        if word_chars is None:
            word_chars = self._WORD_CHARS_WIDE
        row, col = cell
        line_text = self._get_line_text(row, cell_aligned=True)
        if not line_text:
            return

        mask = self._word_cell_mask(line_text, word_chars)
        # 向左找边界
        start = col
        while start > 0 and (start - 1 < len(mask)) and mask[start - 1]:
            start -= 1
        # 向右找边界
        end = col
        while end < len(mask) and mask[end]:
            end += 1

        if start >= end:
            return

        start_row, start_col = row, start
        end_row, end_col = row, end - 1
        total = self._row_count_total()

        # 续行判定：终端软换行，或应用层把长 token 硬折到行尾（如 Claude Code 窄窗口下的 URL）
        def _is_continuation(r):
            return self._is_row_soft_wrapped(r) or self._row_fills_to_edge(r)

        # 向上扩展：单词顶到行首且上一行是被折行的续行 → 接到上一行末尾的单词部分
        # 用 rstrip() 去掉行尾填充空格（应用层按盒子边距折行时，内容并不顶到终端右边缘）
        while start_col == 0 and start_row > 0 and _is_continuation(start_row - 1):
            prev_text = self._get_line_text(start_row - 1, cell_aligned=True).rstrip()
            pmask = self._word_cell_mask(prev_text, word_chars)
            if not prev_text or not pmask[-1]:
                break
            s = len(prev_text)
            while s > 0 and pmask[s - 1]:
                s -= 1
            start_row -= 1
            start_col = s
            if start_col != 0:
                break

        # 向下扩展：单词顶到行尾且本行被折行 → 接到下一行开头的单词部分
        while end_row < total - 1 and _is_continuation(end_row):
            cur_text = self._get_line_text(end_row, cell_aligned=True)
            # 选中的词必须延伸到本可见行内容末尾，才可能是被折行截断的同一个 token；
            # 否则（双击的是行中间的词）不应跨行，避免把下一行的词错误并入。
            if end_col < len(cur_text.rstrip()) - 1:
                break
            next_text = self._get_line_text(end_row + 1, cell_aligned=True)
            nmask = self._word_cell_mask(next_text, word_chars)
            if not next_text or not nmask[0]:
                break
            e = 0
            while e < len(nmask) and nmask[e]:
                e += 1
            end_row += 1
            end_col = e - 1

        self._selection_start = (start_row, start_col)
        self._selection_end = (end_row, end_col)
        self._is_selecting = False

    @_history_gesture
    def _select_line_at(self, cell: tuple):
        """选中整条逻辑行。

        长行因终端宽度不足被自动折成多个可见行（之间无真实换行符）。
        这里向上/向下扩展到同一逻辑行的首尾可见行，让三击/双击选行选中完整内容；
        复制时 _get_selected_text 会把软换行行无缝拼接。
        """
        row, _ = cell
        total = self._row_count_total()

        start_row = row
        while start_row > 0 and self._is_row_soft_wrapped(start_row - 1):
            start_row -= 1
        end_row = row
        while end_row < total - 1 and self._is_row_soft_wrapped(end_row):
            end_row += 1

        self._selection_start = (start_row, 0)
        self._selection_end = (end_row, self.term_cols - 1)
        self._is_selecting = False

    def _get_line_text(self, abs_row: int, *, cell_aligned: bool = False) -> str:
        """获取指定绝对行号的文本

        Args:
            abs_row: 绝对行号（包括历史记录）
            cell_aligned: 选词定位时每个 cell 只取首字符，组合音标不占额外列。
        """
        # 持锁迭代历史/缓冲行对象，避免与读取线程的 feed mutate 撕裂
        with self._screen_lock:
            history = self._get_history_top()
            history_count = len(history)
            total_lines = history_count + self.term_rows

            if abs_row >= total_lines or abs_row < 0:
                return ""

            if abs_row < history_count:
                buffer_line = history[abs_row]
            else:
                buffer_row = abs_row - history_count
                if 0 <= buffer_row < self.term_rows:
                    buffer_line = self.screen.buffer[buffer_row]
                else:
                    return ""

            chars = []
            for col in range(self.screen.columns):
                try:
                    char = buffer_line[col]
                    if hasattr(char, 'data'):
                        chars.append(char.data if char.data else ' ')
                    elif isinstance(char, str):
                        chars.append(char)
                    else:
                        chars.append(' ')
                except (KeyError, IndexError, TypeError):
                    chars.append(' ')
            if cell_aligned:
                return ''.join(ch[0] if ch else ' ' for ch in chars)
            return ''.join(chars)

    # ==================== URL检测和打开 ====================

    def _link_at_pointer(self, pos: QPoint, modifiers) -> str:
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            return ""
        if not (self.PADDING <= pos.x() < self._col_tile(self.term_cols)[0]
                and self.PADDING + self._header_h <= pos.y() < self._row_tile(self.term_rows)[0]):
            return ""
        # 后台回流可能暂时持锁，悬停或按下时不阻塞界面。
        if not self._screen_lock.acquire(blocking=False):
            return ""
        try:
            return self._get_url_at_pos(self._pos_to_cell(pos),
                                        include_plain=bool(modifiers & self._URL_CLICK_MODIFIERS))
        finally:
            self._screen_lock.release()

    def _get_url_at_pos(self, cell: tuple, *, include_plain=True) -> str:
        """获取指定位置的URL

        Args:
            cell: 相对坐标 (display_row, col)
        """
        display_row, col = cell

        with self._screen_lock:
            history_count = self._history_count_locked()
            abs_row = max(0, history_count - self.scroll_offset) + display_row
            if abs_row < history_count:
                line = self.screen.history.top[abs_row]
            else:
                line = self.screen.buffer.get(abs_row - history_count, {})
            char = line.get(col)
            target = getattr(char, 'hyperlink', '')
            if target:
                # 宽字符右半格可能在左半格已被覆盖后残留。
                if not char.data and getattr(line.get(col - 1), 'hyperlink', '') != target:
                    return ""
                return target if self._link_url(target) else ""
            if not include_plain:
                return ""
            # Match the original text, keeping the pointer in string offsets.
            # A combining sequence occupies one cell and a wide glyph's
            # continuation cell contributes no extra character to the URL.
            cells = [getattr(line.get(i), 'data', ' ') for i in range(self.screen.columns)]
            if not 0 <= col < len(cells):
                return ""
            offset = sum(map(len, cells[:col]))
            if not cells[col]:
                offset -= 1
            line_text = ''.join(cells)

        for match in self._url_pattern.finditer(line_text):
            start, end = match.span()
            if start <= offset < end:
                url = match.group()
                if url.startswith('www.'):
                    url = 'https://' + url
                return url
        return ""

    @staticmethod
    def _link_url(url: str):
        target = QUrl(url, QUrl.ParsingMode.StrictMode)
        if not target.isValid():
            return None
        if target.scheme() in ('http', 'https'):
            return target if target.host() else None
        if (target.isLocalFile() and target.authority() in ('', 'localhost')
                and not target.hasQuery()):
            if target.hasFragment():
                fragment = target.fragment()
                if not re.fullmatch(r'L[1-9][0-9]{0,9}', fragment) or int(fragment[1:]) > 2147483647:
                    return None
            target.setHost('')
            path = target.toLocalFile()
            if (os.path.isabs(path) and not path.replace('\\', '/').startswith('//')
                    and '\0' not in path):
                return target
        return None

    def _open_url(self, url: str):
        target = self._link_url(url)
        if target is None:
            return
        if target.isLocalFile():
            line_no = int(target.fragment()[1:]) if target.hasFragment() else 0
            self.file_link_requested.emit(target.toLocalFile(), line_no)
        else:
            QDesktopServices.openUrl(target)

    # ==================== 拖拽文件 ====================

    def dragEnterEvent(self, event: QDragEnterEvent):
        """拖拽进入事件"""
        mime_data = event.mimeData()
        if mime_data is not None and mime_data.hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        """拖拽放下事件 - 插入文件路径"""
        if self._backend is None:
            return

        mime_data = event.mimeData()
        if mime_data is None:
            return

        paths = [url.toLocalFile() for url in mime_data.urls() if url.isLocalFile()]
        self._paste_file_paths(paths)

        event.acceptProposedAction()
