"""
对话框
从 main_window.py 拆分出来的对话框类（及其专用辅助）
"""
import os
import sys
import json
import shutil
import threading
from pathlib import Path

from PyQt6.QtWidgets import (
    QApplication, QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu, QPlainTextEdit, QProxyStyle, QPushButton, QScrollArea, QStyle,
    QSizePolicy, QStyledItemDelegate, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget
)
from message_box import MessageBox as QMessageBox
from message_box import notify
from PyQt6.QtCore import QEvent, QLineF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QFont, QKeySequence, QPainter, QPen, QPixmap, QTextCursor

from config_schema import DEFAULT_NUMBER_MODIFIER, NUMBER_MODIFIERS
from i18n import t
from local_command_categories import category_name, category_names
import local_ai_cli
import model_limits
import proxy_settings
import themes


def _theme_palette(theme) -> dict:
    """对话框配色：以深蓝色板为底（即以前写死的那套值），叠加传入的主题。

    theme 为 None 时老调用方行为不变；传入「浅色」等主题时对话框跟着变。
    只取字符串值（终端色板等嵌套项与 QSS 无关）。
    """
    base = {k: v for k, v in themes.THEMES["深蓝"].items() if isinstance(v, str)}
    if theme:
        base.update({k: v for k, v in theme.items() if isinstance(v, str)})
    return base


def get_default_shell():
    """
    获取系统默认 shell，跨平台支持：
    - macOS/Linux: 优先 $SHELL，然后 zsh -> bash -> sh
    - Windows: cmd.exe
    """
    if sys.platform == 'win32':
        # Windows 平台
        # 默认用 cmd.exe，不用 PowerShell：预设的第一行就是要 spawn 的
        # shell 进程，PowerShell 偶发启动失败/卡住（执行策略、Profile 加载），
        # 会话就整个起不来。用户仍可在预设里手动填 powershell/pwsh。
        if shutil.which('cmd.exe'):
            return 'cmd.exe'
        comspec = os.environ.get('COMSPEC', '')
        if comspec and shutil.which(comspec):
            return comspec
        return 'cmd.exe'
    else:
        # macOS / Linux
        # 首先尝试用户的默认 shell
        user_shell = os.environ.get('SHELL', '')
        if user_shell and shutil.which(os.path.basename(user_shell)):
            return os.path.basename(user_shell)

        # 按优先级尝试常见 shell
        for shell in ['zsh', 'bash', 'sh']:
            if shutil.which(shell):
                return shell

        # 最后的回退
        return 'sh'


def get_terminal_shell():
    """交互式新终端：Windows 优先 PowerShell，其他平台尊重登录 shell。"""
    if sys.platform == 'win32':
        for shell in ('pwsh.exe', 'powershell.exe'):
            if shutil.which(shell):
                return shell
    return get_default_shell()


class _IndentingPlainTextEdit(QPlainTextEdit):
    """命令编辑框：像代码编辑器一样用 Tab/Shift+Tab 缩进，4 空格为一级。

    - Tab：有选区 → 选中的每一行整体右移 4 空格；无选区 → 光标处插入 4 空格。
    - Shift+Tab：选中的每一行（或当前行）左移，去掉行首最多 4 个空格（兼容已有 Tab）。
    """
    _INDENT = "    "  # 4 空格

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()
        # Shift+Tab 在 Qt 里以 Key_Backtab 到达
        if key == Qt.Key.Key_Backtab or (
                key == Qt.Key.Key_Tab and mods & Qt.KeyboardModifier.ShiftModifier):
            self._dedent()
            return
        if key == Qt.Key.Key_Tab and mods == Qt.KeyboardModifier.NoModifier:
            if self.textCursor().hasSelection():
                self._indent()
            else:
                self.insertPlainText(self._INDENT)
            return
        super().keyPressEvent(event)

    def _block_range(self):
        """当前选区（或光标）覆盖的 [首行号, 末行号]。"""
        cur = self.textCursor()
        start, end = cur.selectionStart(), cur.selectionEnd()
        doc = self.document()
        first = doc.findBlock(start).blockNumber()
        last = doc.findBlock(end).blockNumber()
        # 选区终点恰好落在行首（且非空选）→ 那一行不计入
        if end > start and doc.findBlock(end).position() == end:
            last = max(first, last - 1)
        return first, last

    def _reselect(self, first, last):
        doc = self.document()
        fb = doc.findBlockByNumber(first)
        lb = doc.findBlockByNumber(last)
        cur = self.textCursor()
        cur.setPosition(fb.position())
        cur.setPosition(lb.position() + len(lb.text()),
                        QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cur)

    def _indent(self):
        first, last = self._block_range()
        doc = self.document()
        cur = self.textCursor()
        cur.beginEditBlock()
        for bn in range(first, last + 1):
            c = QTextCursor(doc.findBlockByNumber(bn))
            c.movePosition(QTextCursor.MoveOperation.StartOfBlock)
            c.insertText(self._INDENT)
        cur.endEditBlock()
        self._reselect(first, last)

    def _dedent(self):
        first, last = self._block_range()
        doc = self.document()
        cur = self.textCursor()
        cur.beginEditBlock()
        for bn in range(first, last + 1):
            block = doc.findBlockByNumber(bn)
            text = block.text()
            remove = 0
            while (remove < len(self._INDENT) and remove < len(text)
                   and text[remove] == ' '):
                remove += 1
            if remove == 0 and text.startswith('\t'):
                remove = 1  # 兼容历史上用 Tab 缩进的行
            if remove:
                c = QTextCursor(block)
                c.movePosition(QTextCursor.MoveOperation.StartOfBlock)
                for _ in range(remove):
                    c.deleteChar()
        cur.endEditBlock()
        self._reselect(first, last)


class _PresetNameStyle(QProxyStyle):
    def pixelMetric(self, metric, option=None, widget=None):
        value = super().pixelMetric(metric, option, widget)
        if metric == QStyle.PixelMetric.PM_TextCursorWidth:
            return max(2, value)
        return value


def _preset_name_pointer():
    """双描边工字指针在输入背景和选区上都有对比度。"""
    pixmap = QPixmap(32, 32)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    strokes = [QLineF(8, 2, 8, 14), QLineF(4, 2, 12, 2), QLineF(4, 14, 12, 14)]
    painter = QPainter(pixmap)
    for color, width in (("#202020", 3), ("#ffffff", 1)):
        painter.setPen(QPen(QColor(color), width))
        painter.drawLines(strokes)
    painter.end()
    return QCursor(pixmap, 8, 8)


class _PresetNameDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        # 隐藏横向滚动条还不够：Qt 仍可能按全文宽度布局，导致省略号不生效。
        # 宽度交给列表视口，保留字体和主题决定的行高。
        size.setWidth(0)
        return size


def confirm_preset_run(parent, preset, commands):
    if preset.get("confirm_before_run") is not True:
        return True
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(t("preset.confirm_before_run"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(t("preset.run_question", name=preset.get("name") or t("common.unnamed")))
    box.setInformativeText("\n".join(commands))
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
    box.action(t("explorer.run"))
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    return box.exec() == QMessageBox.StandardButton.Yes


class PresetDialog(QDialog):
    """预设命令管理对话框"""

    def __init__(self, presets: list, parent=None, auto_add: bool = False, title: str = None,
                 theme: dict = None, *, selected_row: int | None = None, categories: list | None = None):
        super().__init__(parent)
        self._theme = _theme_palette(theme)
        self.presets = [p.copy() for p in presets]  # 深拷贝
        self.categories = None if categories is None else category_names(categories, self.presets)
        if self.categories is not None:
            self._normalize_preset_categories(self.presets)
        self._auto_add = auto_add
        self.setWindowTitle(title or t("preset.manage_title"))
        self.setMinimumSize(600, 450)
        self.resize(820, 600)

        # 使用唯一 ID 来稳定关联 item 和 preset（避免拖拽时数据丢失）
        self._preset_id_counter = 0
        self._preset_map = {}  # id -> preset
        for p in self.presets:
            pid = self._next_preset_id()
            p['_id'] = pid
            self._preset_map[pid] = p

        # 关闭标志，防止关闭时触发信号处理
        self._closing = False

        self._setup_ui()
        self._apply_style()
        if selected_row is not None and 0 <= selected_row < self.preset_list.count():
            self.preset_list.setCurrentRow(selected_row)
            self.preset_list.scrollToItem(self.preset_list.currentItem())

        # 如果是添加模式，自动创建新预设
        if self._auto_add:
            QTimer.singleShot(0, self._add_preset)

    def _next_preset_id(self):
        """生成下一个唯一 ID"""
        self._preset_id_counter += 1
        return self._preset_id_counter

    def _get_preset_by_id(self, pid):
        """通过 ID 获取 preset"""
        return self._preset_map.get(pid)

    def _setup_ui(self):
        # 主布局
        main_layout = QVBoxLayout(self)

        # 内容区域（水平布局）
        content_layout = QHBoxLayout()

        # 左侧：预设列表
        left_layout = QVBoxLayout()
        left_layout.addWidget(QLabel(t("preset.list_label")))

        self.preset_list = QListWidget()
        self.preset_list.setItemDelegate(_PresetNameDelegate(self.preset_list))
        # 长名称不撑出横向滚动条，避免它遮住底部条目；完整名称由提示和编辑框展示。
        self.preset_list.setWordWrap(False)
        self.preset_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.preset_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.preset_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.preset_list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.preset_list.setUniformItemSizes(True)
        self.preset_list.currentRowChanged.connect(self._on_selection_changed)
        # 启用拖拽排序
        self.preset_list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.preset_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.preset_list.model().rowsMoved.connect(self._on_rows_moved)
        left_layout.addWidget(self.preset_list)

        # 按钮组
        btn_layout = QHBoxLayout()
        self.add_btn = QPushButton(t("preset.new"))
        self.add_btn.clicked.connect(self._add_preset)
        self.save_btn = QPushButton(t("preset.save"))
        self.save_btn.clicked.connect(self._save_current_preset)
        self.save_btn.setToolTip(t("preset.save_tooltip"))
        self.delete_btn = QPushButton(t("preset.delete"))
        self.delete_btn.clicked.connect(self._delete_preset)
        btn_layout.addWidget(self.add_btn)
        btn_layout.addWidget(self.save_btn)
        btn_layout.addWidget(self.delete_btn)
        left_layout.addLayout(btn_layout)

        content_layout.addLayout(left_layout, 1)

        # 右侧：编辑区
        right_layout = QVBoxLayout()

        # 名称
        name_layout = QHBoxLayout()
        name_layout.addWidget(QLabel(t("preset.name_label")))
        self.name_edit = QLineEdit()
        name_style = _PresetNameStyle()
        name_style.setParent(self.name_edit)
        self.name_edit.setStyle(name_style)
        self.name_edit.setCursor(_preset_name_pointer())
        self.name_edit.textChanged.connect(self._on_name_changed)
        name_layout.addWidget(self.name_edit)
        right_layout.addLayout(name_layout)
        if self.categories is not None:
            category_layout = QHBoxLayout()
            category_label = QLabel(t("preset.category"))
            self.category_combo = QComboBox()
            category_label.setBuddy(self.category_combo)
            self.category_combo.setAccessibleName(category_label.text())
            self.category_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            self.category_combo.currentIndexChanged.connect(self._assign_category)
            category_layout.addWidget(category_label)
            category_layout.addWidget(self.category_combo, 1)
            category_button = QPushButton(t("preset.manage_categories"))
            category_menu = QMenu(category_button)
            category_menu.addAction(t("preset.new_category"), lambda: self._edit_category())
            self.rename_category_action = category_menu.addAction(
                t("preset.rename_category"), self._rename_category)
            self.remove_category_action = category_menu.addAction(t("preset.remove_category"), self._remove_category)
            category_button.setMenu(category_menu)
            category_layout.addWidget(category_button)
            right_layout.addLayout(category_layout)
        self.pin_checkbox = QCheckBox(t("preset.pin_quick_command"))
        self.pin_checkbox.setEnabled(False)
        self.pin_checkbox.clicked.connect(lambda checked: self._set_preset_flag("pinned", checked))
        right_layout.addWidget(self.pin_checkbox)
        self.confirm_checkbox = QCheckBox(t("preset.confirm_before_run"))
        self.confirm_checkbox.setEnabled(False)
        self.confirm_checkbox.clicked.connect(lambda checked: self._set_preset_flag("confirm_before_run", checked))
        right_layout.addWidget(self.confirm_checkbox)
        from session_ui import durations, tr, warning
        self.persistence = durations()
        self.persistence.insertItem(0, tr('普通终端', 'Ordinary terminal', 'Terminal ordinaire'), None)
        self.persistence.setCurrentIndex(0)
        self.persistence.setToolTip(warning())
        self.persistence.activated.connect(self._change_persistence)
        persistence_row = QHBoxLayout()
        persistence_row.addWidget(QLabel(tr('手动启动后保活', 'Keep manual starts', 'Persistance au lancement manuel')))
        persistence_row.addWidget(self.persistence)
        right_layout.addLayout(persistence_row)

        # 命令（多行）
        right_layout.addWidget(QLabel(t("preset.commands_label")))
        self.commands_edit = _IndentingPlainTextEdit()
        self.commands_edit.setPlaceholderText(t("preset.commands_placeholder"))
        self.commands_edit.setToolTip(t("preset.commands_proxy_tip"))
        self.commands_edit.textChanged.connect(self._on_commands_changed)
        right_layout.addWidget(self.commands_edit)

        # 常驻提示：代理 + PowerShell 必须用 $env: 形式，否则 login claude 会失败
        proxy_tip = QLabel(t("preset.commands_proxy_tip"))
        proxy_tip.setWordWrap(True)
        proxy_tip.setStyleSheet("color: #f0a020; font-size: 11px;")
        right_layout.addWidget(proxy_tip)

        content_layout.addLayout(right_layout, 2)

        main_layout.addLayout(content_layout)

        self.transfer_status = QLabel()
        self.transfer_status.setWordWrap(True)
        main_layout.addWidget(self.transfer_status)

        # 底部按钮
        footer = QHBoxLayout()
        self.copy_json_btn = QPushButton(t("preset.copy_json"))
        self.copy_json_btn.clicked.connect(self._copy_json)
        self.import_json_btn = QPushButton(t("preset.import_json"))
        self.import_json_btn.clicked.connect(self._import_json)
        footer.addWidget(self.copy_json_btn)
        footer.addWidget(self.import_json_btn)
        footer.addStretch()
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        footer.addWidget(button_box)
        main_layout.addLayout(footer)

        # 填充列表
        self._populate_list()
        self._refresh_categories()

    def _apply_style(self):
        c = self._theme
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {c['bg_dark']};
                color: {c['text']};
            }}
            QLabel, QCheckBox {{
                color: {c['text_dim']};
            }}
            QLineEdit, QPlainTextEdit, QComboBox {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                padding: 6px;
                color: {c['text']};
            }}
            QLineEdit:focus, QPlainTextEdit:focus {{
                border-color: {c['accent']};
            }}
            QComboBox QAbstractItemView {{
                background-color: {c['bg_medium']};
                color: {c['text']};
                selection-background-color: {c['accent']};
            }}
            QListWidget {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                color: {c['text']};
            }}
            QListWidget::item:selected {{
                background-color: {c['accent']};
                color: #ffffff;
            }}
            QListWidget::item {{
                padding: 6px 8px;
            }}
            QListWidget QScrollBar:vertical {{
                background: {c['bg_medium']};
                width: 14px;
                margin: 0;
            }}
            QListWidget QScrollBar::handle:vertical {{
                background: {c['text_dim']};
                min-height: 28px;
                border: 3px solid {c['bg_medium']};
                border-radius: 6px;
            }}
            QListWidget QScrollBar::add-line:vertical,
            QListWidget QScrollBar::sub-line:vertical {{
                height: 0;
            }}
            QListWidget QScrollBar::add-page:vertical,
            QListWidget QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
            QPushButton {{
                background-color: {c['bg_lighter']};
                border: none;
                border-radius: 4px;
                padding: 8px 16px;
                color: {c['text']};
            }}
            QPushButton:hover {{
                background-color: {c['bg_hover']};
            }}
        """)

    def _set_preset_item_name(self, item, preset):
        name = preset.get('name', t("preset.unnamed"))
        # 名称中的换行也只影响显示，不修改保存或导出的原始名称。
        prefix = '★  ' if preset.get('pinned') is True else ''
        category = category_name(preset.get("category")) if self.categories is not None else ""
        suffix = f"  ·  {category}" if category else ""
        item.setText(prefix + ' '.join(name.splitlines()) + suffix)
        item.setToolTip(name + suffix)

    def _selected_preset(self):
        item = self.preset_list.currentItem()
        return self._get_preset_by_id(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def _normalize_preset_categories(self, presets):
        canonical = {name.casefold(): name for name in self.categories}
        for preset in presets:
            name = category_name(preset.pop("category", None))
            if name:
                preset["category"] = canonical[name.casefold()]

    def _refresh_categories(self):
        if self.categories is None:
            return
        preset = self._selected_preset()
        selected = category_name(preset.get("category")) if preset else ""
        combo = self.category_combo
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(t("preset.no_category"), "")
        for name in self.categories:
            combo.addItem(name, name)
        key = (selected or "").casefold()
        combo.setCurrentIndex(next((i for i, name in enumerate(self.categories, 1)
                                    if name.casefold() == key), 0))
        combo.blockSignals(False)
        combo.setEnabled(preset is not None)
        self.rename_category_action.setEnabled(bool(self.categories))
        self.remove_category_action.setEnabled(bool(self.categories))

    def _assign_category(self, _index):
        preset = self._selected_preset()
        if preset is None:
            return
        name = self.category_combo.currentData()
        if name:
            preset["category"] = name
        else:
            preset.pop("category", None)
        self._set_preset_item_name(self.preset_list.currentItem(), preset)

    def _edit_category(self, previous=""):
        title = t("preset.rename_category" if previous else "preset.new_category")
        value, accepted = QInputDialog.getText(self, title, t("preset.category"), text=previous)
        name = category_name(value)
        if not accepted or not name or name == previous:
            return
        if any(existing != previous and existing.casefold() == name.casefold() for existing in self.categories):
            QMessageBox.information(self, title, t("preset.category_exists"))
            return
        if previous:
            self._replace_category(previous, name)
        else:
            self.categories.append(name)
            self._refresh_categories()

    def _choose_category(self, title):
        if not self.categories:
            return ""
        selected = max(0, self.category_combo.currentIndex() - 1)
        name, accepted = QInputDialog.getItem(
            self, title, t("preset.category"), self.categories, selected, False)
        return name if accepted else ""

    def _rename_category(self):
        name = self._choose_category(t("preset.rename_category"))
        if name:
            self._edit_category(name)

    def _remove_category(self):
        name = self._choose_category(t("preset.remove_category"))
        if name:
            self._replace_category(name, "")

    def _replace_category(self, previous, name):
        index = self.categories.index(previous)
        if name:
            self.categories[index] = name
        else:
            self.categories.pop(index)
        for row in range(self.preset_list.count()):
            item = self.preset_list.item(row)
            preset = self._get_preset_by_id(item.data(Qt.ItemDataRole.UserRole))
            if category_name(preset.get("category")).casefold() == previous.casefold():
                if name:
                    preset["category"] = name
                else:
                    preset.pop("category", None)
                self._set_preset_item_name(item, preset)
        self._refresh_categories()

    def _populate_list(self):
        self.preset_list.clear()
        for preset in self.presets:
            item = QListWidgetItem()
            self._set_preset_item_name(item, preset)
            item.setData(Qt.ItemDataRole.UserRole, preset.get('_id'))  # 只存储 ID（避免拖拽时数据丢失）
            self.preset_list.addItem(item)
        if self.presets:
            self.preset_list.setCurrentRow(0)

    def _change_persistence(self):
        preset = self._selected_preset()
        if preset is not None:
            ttl = self.persistence.currentData()
            if ttl is None:
                preset.pop('background_seconds', None)
            else:
                preset['background_seconds'] = ttl

    def _on_selection_changed(self, row):
        if self._closing:
            return
        self._refresh_categories()
        if 0 <= row < self.preset_list.count():
            item = self.preset_list.item(row)
            pid = item.data(Qt.ItemDataRole.UserRole) if item else None
            preset = self._get_preset_by_id(pid) if pid else None
            if preset:
                self.name_edit.blockSignals(True)
                self.commands_edit.blockSignals(True)
                self.name_edit.setText(preset.get('name', ''))
                self.commands_edit.setPlainText('\n'.join(preset.get('commands', [])))
                self.pin_checkbox.setChecked(preset.get('pinned') is True)
                self.confirm_checkbox.setChecked(preset.get("confirm_before_run") is True)
                self.persistence.setCurrentIndex(max(0, self.persistence.findData(preset.get('background_seconds'))))
                self.persistence.setEnabled(True)
                self.confirm_checkbox.setEnabled(True)
                self.pin_checkbox.setEnabled(True)
                self.name_edit.blockSignals(False)
                self.commands_edit.blockSignals(False)
                return
        # 清空时也阻止信号，避免触发不必要的更新
        self.name_edit.blockSignals(True)
        self.commands_edit.blockSignals(True)
        self.name_edit.clear()
        self.commands_edit.clear()
        self.persistence.setCurrentIndex(0)
        self.persistence.setEnabled(False)
        self.confirm_checkbox.setChecked(False)
        self.confirm_checkbox.setEnabled(False)
        self.pin_checkbox.setChecked(False)
        self.pin_checkbox.setEnabled(False)
        self.name_edit.blockSignals(False)
        self.commands_edit.blockSignals(False)

    def _on_name_changed(self, text):
        if self._closing:
            return
        row = self.preset_list.currentRow()
        item = self.preset_list.item(row) if row >= 0 else None
        pid = item.data(Qt.ItemDataRole.UserRole) if item else None
        preset = self._get_preset_by_id(pid) if pid else None
        if preset:
            preset['name'] = text
            self._set_preset_item_name(item, preset)

    def _set_preset_flag(self, key, checked):
        item = self.preset_list.currentItem()
        preset = self._get_preset_by_id(item.data(Qt.ItemDataRole.UserRole)) if item else None
        if preset is None:
            return
        if checked:
            preset[key] = True
        else:
            preset.pop(key, None)
        self._set_preset_item_name(item, preset)

    def _on_commands_changed(self):
        if self._closing:
            return
        row = self.preset_list.currentRow()
        item = self.preset_list.item(row) if row >= 0 else None
        pid = item.data(Qt.ItemDataRole.UserRole) if item else None
        preset = self._get_preset_by_id(pid) if pid else None
        if preset:
            text = self.commands_edit.toPlainText()
            commands = [line for line in text.split('\n') if line.strip()]
            preset['commands'] = commands

    def _add_preset(self):
        pid = self._next_preset_id()
        new_preset = {
            '_id': pid,
            'name': t("preset.default_name", n=len(self.presets) + 1),
            'commands': [get_default_shell()]
        }
        self.presets.append(new_preset)
        self._preset_map[pid] = new_preset
        item = QListWidgetItem()
        self._set_preset_item_name(item, new_preset)
        item.setData(Qt.ItemDataRole.UserRole, pid)  # 只存储 ID
        self.preset_list.addItem(item)
        self.preset_list.setCurrentRow(len(self.presets) - 1)

    def _delete_preset(self):
        row = self.preset_list.currentRow()
        item = self.preset_list.item(row) if row >= 0 else None
        pid = item.data(Qt.ItemDataRole.UserRole) if item else None
        preset = self._get_preset_by_id(pid) if pid else None
        if preset and preset in self.presets:
            self.presets.remove(preset)
            if pid in self._preset_map:
                del self._preset_map[pid]
            self.preset_list.takeItem(row)

    def _save_current_preset(self):
        """保存当前编辑的预设"""
        row = self.preset_list.currentRow()
        item = self.preset_list.item(row) if row >= 0 else None
        pid = item.data(Qt.ItemDataRole.UserRole) if item else None
        preset = self._get_preset_by_id(pid) if pid else None
        if preset:
            self._set_preset_item_name(item, preset)
        else:
            QMessageBox.warning(self, t("preset.cannot_save"), t("preset.select_first"))

    def _on_rows_moved(self, parent, start, end, destination, row):
        """拖拽排序后同步 presets 列表顺序"""
        if self._closing:
            return
        # 根据 item 的新顺序重新排列 presets 列表
        new_presets = []
        for i in range(self.preset_list.count()):
            item = self.preset_list.item(i)
            pid = item.data(Qt.ItemDataRole.UserRole)
            preset = self._get_preset_by_id(pid) if pid else None
            if preset:
                new_presets.append(preset)
        self.presets = new_presets

    def _copy_json(self):
        """复制当前列表（包括尚未关闭管理框的编辑），不携带内部 ID。"""
        data = {"presets": self.get_presets()}
        if self.categories:
            data["categories"] = self.categories
        QApplication.clipboard().setText(json.dumps(data, ensure_ascii=False, indent=2))
        self.transfer_status.setText(t("preset.json_copied", n=len(self.presets)))

    @staticmethod
    def _parse_presets_json(text):
        return PresetDialog._validate_imported_presets(json.loads(text))

    @staticmethod
    def _validate_imported_presets(data):
        presets = data.get('presets') if isinstance(data, dict) else data
        if not isinstance(presets, list):
            raise ValueError(t("preset.json_structure_error"))
        result = []
        for index, preset in enumerate(presets, 1):
            if (not isinstance(preset, dict)
                    or not isinstance(preset.get('name'), str)
                    or not isinstance(preset.get('commands'), list)
                    or not all(isinstance(command, str) for command in preset['commands'])):
                raise ValueError(t("preset.json_entry_error", n=index))
            result.append({key: value for key, value in preset.items() if key != '_id'})
        return result

    def _import_json(self):
        dialog = QDialog(self)
        dialog.setWindowTitle(t("preset.import_json"))
        dialog.resize(560, 380)
        layout = QVBoxLayout(dialog)
        hint = QLabel(t("preset.json_import_hint"))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        editor = QPlainTextEdit()
        editor.setPlaceholderText('{"presets": [{"name": "ssh", "commands": ["ssh server"]}]}')
        editor.setPlainText(QApplication.clipboard().text())
        layout.addWidget(editor)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(lambda: self._apply_json_import(editor.toPlainText(), dialog))
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _apply_json_import(self, text, dialog):
        # 先验证全部条目；错误时保留输入和现有列表，让用户直接修正。
        try:
            data = json.loads(text)
            imported = self._validate_imported_presets(data)
        except (ValueError, RecursionError) as exc:
            QMessageBox.warning(dialog, t("preset.json_import_error"), str(exc))
            return
        existing = self.get_presets()
        if self.categories is not None:
            categories = data.get("categories") if isinstance(data, dict) else None
            # Keep the imported category order, including empty categories.
            self.categories = category_names(self.categories + category_names(categories, imported), [])
            self._normalize_preset_categories(imported)
        added = 0
        for preset in imported:
            if preset in existing:
                continue
            existing.append(preset.copy())
            pid = self._next_preset_id()
            preset['_id'] = pid
            self.presets.append(preset)
            self._preset_map[pid] = preset
            added += 1
        if added:
            self._populate_list()
            self.preset_list.setCurrentRow(len(self.presets) - added)
        self._refresh_categories()
        self.transfer_status.setText(t(
            "preset.json_imported", n=added, skipped=len(imported) - added))
        dialog.accept()

    def accept(self):
        # Edits are already synchronized by the field signals. Re-reading the
        # command editor here would split untouched multi-line command entries.
        self._closing = True
        super().accept()

    def get_presets(self):
        # 返回不包含内部 _id 字段的 preset 列表
        result = []
        for p in self.presets:
            preset_copy = {k: v for k, v in p.items() if k != '_id'}
            result.append(preset_copy)
        return result


class _ProxyCombo(QComboBox):
    """Refresh on open so changes from another window are immediately available."""

    def showPopup(self):
        current = self.currentText()
        self.blockSignals(True)
        self.lineEdit().blockSignals(True)
        try:
            self.clear()
            self.addItem(t("git.proxy_none"), '')
            for url in proxy_settings.history():
                self.addItem(url, url)
            self.setCurrentIndex(self.findData(proxy_settings.saved_url(current)))
            self.setEditText(current)
        finally:
            self.lineEdit().blockSignals(False)
            self.blockSignals(False)
        super().showPopup()


class _TokenLimitsLabel(QLabel):
    """Reserve all wrapped lines in the nested advanced settings grid."""

    def _fit_lines(self):
        # A previous minimum clamps heightForWidth even after widening.
        self.setMinimumHeight(0)
        self.setMinimumHeight(max(0, self.heightForWidth(self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._fit_lines()

    def setText(self, text):
        if self.text() != text:
            super().setText(text)
            if self.isVisible():
                self._fit_lines()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_lines()


class LLMConfigDialog(QDialog):
    """LLM API 配置管理对话框"""

    _cli_test_finished = pyqtSignal(object, str)
    _models_loaded = pyqtSignal(str, list)

    # 默认配置模板
    DEFAULT_CONFIG = {
        'name': t("llm.new_config_name"),
        'api_base': 'https://api.openai.com/v1',
        'api_key': '',
        'model': 'gpt-4',
        'timeout': 30,
        'max_tokens': 4096,
        'temperature': 1.0,
        'top_p': 1.0,
        'proxy': ''
    }

    def __init__(self, configs: list, default_index: int = 0, parent=None,
                 theme: dict = None, *, window_scope=False, window_proxy=None, legacy_proxy=None):
        super().__init__(parent)
        self.window_scope = window_scope
        self.window_proxy = window_proxy
        self.window_proxy_changed = False
        self.legacy_proxy = legacy_proxy
        self._theme = _theme_palette(theme)
        self.configs = [c.copy() for c in configs]
        for cfg in self.configs:
            if 'cli_options' in cfg:
                cfg['cli_options'] = self._sanitize_cli_options(cfg['cli_options'])
        self.default_index = default_index if 0 <= default_index < len(configs) else 0
        self.setWindowTitle(t("llm.config_title"))
        self.resize(760, 500)

        # 使用唯一 ID 来稳定关联 item 和 config
        self._invalid_numbers = {}
        self._config_id_counter = 0
        self._config_map = {}  # id -> config
        for c in self.configs:
            cid = self._next_config_id()
            c['_id'] = cid
            self._config_map[cid] = c

        # 关闭标志
        self._closing = False
        # API Key 显示状态
        self._api_key_visible = False

        self._cli_test_cancel = None
        self._cli_test_finished.connect(self._finish_cli_test)
        self.finished.connect(self._cancel_cli_test)
        self._setup_ui()
        self._apply_style()
        self.save_settings = None
        self._initial_settings = self._settings_snapshot()

    def _settings_snapshot(self):
        # Editing one field fills missing defaults in older profiles. Compare
        # effective values, without list selection or temporary item IDs.
        profiles = []
        for cfg in self.get_configs():
            profile = {**self.DEFAULT_CONFIG, 'api_base': '', 'model': '', 'name': '',
                       'for_git': False, 'for_completion': False, **cfg}
            if cfg.get('cli'):
                profile['cli_timeout'] = local_ai_cli.cli_timeout(cfg)
            profile['cli_options'] = {
                cli: {k: v for k, v in options.items() if v}
                for cli, options in cfg.get('cli_options', {}).items() if any(options.values())
            }
            profiles.append(profile)
        return profiles, self.get_default_index(), self.window_proxy

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Cancel):
            event.accept()
            if not event.isAutoRepeat():
                self.close()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        # The explicit Cancel button calls reject() directly and skips this prompt.
        if self._first_invalid_number() or self._settings_snapshot() != self._initial_settings:
            buttons = QMessageBox.StandardButton
            choice = QMessageBox.question(
                self, t('llm.config_title'), t('llm.save_changes'),
                buttons.Save | buttons.Discard | buttons.Cancel, buttons.Cancel)
            if choice == buttons.Save:
                self.accept()
                # Proxy validation can keep the editor open.
                event.setAccepted(self.result() == QDialog.DialogCode.Accepted)
                return
            if choice != buttons.Discard:
                event.ignore()
                return
        super().closeEvent(event)

    def _next_config_id(self):
        """生成下一个唯一 ID"""
        self._config_id_counter += 1
        return self._config_id_counter

    def _get_config_by_id(self, cid):
        """通过 ID 获取 config"""
        return self._config_map.get(cid)

    def _setup_ui(self):
        # 主布局
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(16, 14, 16, 12)
        # A fixed widget minimum overrides Qt's layout minimum. Keep the
        # original width floor but let translated controls demand more space.
        margins = main_layout.contentsMargins()
        main_layout.addStrut(680 - margins.left() - margins.right())
        main_layout.setSpacing(10)

        # 内容区域（水平布局）
        content_layout = QHBoxLayout()
        content_layout.setSpacing(16)

        # 左侧：配置列表，标题行内嵌「＋/－」按钮
        left_layout = QVBoxLayout()
        left_layout.setSpacing(6)

        list_header = QHBoxLayout()
        list_label = QLabel(t("llm.config_list_label"))
        list_label.setObjectName("sectionLabel")
        list_header.addWidget(list_label)
        list_header.addStretch()
        self.add_btn = QPushButton("＋")
        self.add_btn.setObjectName("iconBtn")
        self.add_btn.setToolTip(t("llm.new_tooltip"))
        self.add_btn.clicked.connect(self._add_config)
        self.delete_btn = QPushButton("－")
        self.delete_btn.setObjectName("iconBtn")
        self.delete_btn.setToolTip(t("llm.delete_tooltip"))
        self.delete_btn.clicked.connect(self._delete_config)
        list_header.addWidget(self.add_btn)
        list_header.addWidget(self.delete_btn)
        left_layout.addLayout(list_header)

        self.config_list = QListWidget()
        self.config_list.currentRowChanged.connect(self._on_selection_changed)
        # 启用拖拽排序
        self.config_list.setDragDropMode(QListWidget.DragDropMode.InternalMove)
        self.config_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.config_list.model().rowsMoved.connect(self._on_rows_moved)
        left_layout.addWidget(self.config_list)

        # JSON 导入/导出
        json_btn_layout = QHBoxLayout()
        json_btn_layout.setSpacing(6)
        self.copy_json_btn = QPushButton(t("llm.export_json"))
        self.copy_json_btn.setObjectName("linkBtn")
        self.copy_json_btn.setToolTip(t("llm.copy_json_tooltip"))
        self.copy_json_btn.clicked.connect(self._copy_as_json)
        self.paste_json_btn = QPushButton(t("llm.import_json"))
        self.paste_json_btn.setObjectName("linkBtn")
        self.paste_json_btn.setToolTip(t("llm.paste_json_tooltip"))
        self.paste_json_btn.clicked.connect(self._paste_as_json)
        json_btn_layout.addWidget(self.copy_json_btn)
        json_btn_layout.addWidget(self.paste_json_btn)
        json_btn_layout.addStretch()
        left_layout.addLayout(json_btn_layout)

        content_layout.addLayout(left_layout, 1)

        # 右侧：编辑区（无选中配置时整体禁用）
        self.editor_panel = QWidget()
        right_layout = QVBoxLayout(self.editor_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(8)

        edit_label = QLabel(t("llm.edit_label"))
        edit_label.setObjectName("sectionLabel")
        right_layout.addWidget(edit_label)

        form_layout = QFormLayout()
        form_layout.setSpacing(10)
        form_layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        # 名称
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText(t("llm.name_placeholder"))
        self.name_edit.textChanged.connect(self._on_name_changed)
        form_layout.addRow(t("llm.name_label"), self.name_edit)

        # 用途：默认 / 补全 / Git（可勾选胶囊，替代原先左侧的三个按钮）
        role_layout = QHBoxLayout()
        role_layout.setContentsMargins(0, 0, 0, 0)
        role_layout.setSpacing(8)
        self.default_chip = QPushButton(t("llm.chip_default"))
        self.default_chip.setToolTip(t("llm.set_default_tooltip"))
        self.default_chip.clicked.connect(self._on_default_chip)
        self.completion_chip = QPushButton(t("llm.chip_completion"))
        self.completion_chip.setToolTip(t("llm.set_completion_tooltip"))
        self.completion_chip.clicked.connect(
            lambda checked: self._on_role_chip('for_completion', checked))
        self.git_chip = QPushButton(t("llm.chip_git"))
        self.git_chip.setToolTip(t("llm.set_git_tooltip"))
        self.git_chip.clicked.connect(
            lambda checked: self._on_role_chip('for_git', checked))
        for chip in (self.default_chip, self.completion_chip, self.git_chip):
            chip.setCheckable(True)
            chip.setProperty('roleChip', True)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            role_layout.addWidget(chip)
        role_layout.addStretch()
        role_widget = QWidget()
        role_widget.setLayout(role_layout)
        form_layout.addRow(t("llm.role_label"), role_widget)

        self.source_combo = QComboBox()
        self.source_combo.addItem("API", '')
        for cli, label in local_ai_cli.PROVIDERS.items():
            self.source_combo.addItem(label + " (CLI)", cli)
        self.source_combo.currentIndexChanged.connect(self._source_changed)
        form_layout.addRow(t("llm.source"), self.source_combo)
        self._model_choices = {}
        self._models_loaded.connect(self._receive_model_choices)
        self.cli_model_combo = QComboBox()
        self.cli_model_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cli_model_combo.setEditable(True)
        self.cli_model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cli_model_combo.setCompleter(None)
        self.cli_model_combo.activated.connect(self._select_cli_model)
        self.cli_model = self.cli_model_combo.lineEdit()
        self.cli_model.setPlaceholderText(t("llm.cli_default"))
        self.cli_model.setMaxLength(200)
        self.cli_model.textEdited.connect(self._cli_options_changed)
        form_layout.addRow(t("llm.model_label"), self.cli_model_combo)
        self.cli_effort = QComboBox()
        self.cli_effort.activated.connect(self._cli_options_changed)
        form_layout.addRow(t("llm.cli_effort"), self.cli_effort)
        self.cli_status = QLabel()
        self.cli_status.setWordWrap(True)
        self.test_cli_btn = QPushButton(t("llm.cli_test"))
        self.test_cli_btn.setAutoDefault(False)
        self.test_cli_btn.clicked.connect(self._test_cli)
        self.cli_info = QWidget()
        info_layout = QHBoxLayout(self.cli_info)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.addWidget(self.cli_status, 1)
        info_layout.addWidget(self.test_cli_btn)
        form_layout.addRow(self.cli_info)
        self.source_form = form_layout

        # API Base URL
        self.api_base_edit = QLineEdit()
        self.api_base_edit.setPlaceholderText("https://api.openai.com/v1")
        self.api_base_edit.textChanged.connect(self._on_field_changed)
        form_layout.addRow("API URL:", self.api_base_edit)

        # API Key (带显示/隐藏切换)
        api_key_layout = QHBoxLayout()
        api_key_layout.setContentsMargins(0, 0, 0, 0)
        api_key_layout.setSpacing(6)
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("sk-...")
        self.api_key_edit.textChanged.connect(self._on_field_changed)
        api_key_layout.addWidget(self.api_key_edit)

        self.toggle_key_btn = QPushButton(t("llm.show_key"))
        self.toggle_key_btn.setObjectName("linkBtn")
        self.toggle_key_btn.setMinimumWidth(56)
        self.toggle_key_btn.clicked.connect(self._toggle_api_key_visibility)
        api_key_layout.addWidget(self.toggle_key_btn)

        api_key_widget = QWidget()
        api_key_widget.setLayout(api_key_layout)
        form_layout.addRow("API Key:", api_key_widget)

        # 模型名称
        self.model_edit = QLineEdit()
        self.model_edit.setPlaceholderText("gpt-4")
        self.model_edit.textChanged.connect(self._on_field_changed)
        form_layout.addRow(t("llm.model_label"), self.model_edit)

        self.api_fields = (self.api_base_edit, api_key_widget, self.model_edit)
        right_layout.addLayout(form_layout)

        # 高级参数（默认折叠：超时/最大 Tokens/温度/Top P/代理）
        self.adv_toggle = QPushButton("▸ " + t("llm.advanced"))
        self.adv_toggle.setObjectName("advToggle")
        self.adv_toggle.setCheckable(True)
        self.adv_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.adv_toggle.toggled.connect(self._toggle_advanced)
        right_layout.addWidget(self.adv_toggle)

        self.timeout_edit = QLineEdit()
        self.timeout_edit.setPlaceholderText("30")
        self.timeout_edit.textChanged.connect(self._on_field_changed)
        self.timeout_edit.textEdited.connect(self._cli_connection_edited)
        self.max_tokens_edit = QLineEdit()
        self.max_tokens_edit.setPlaceholderText("4096")
        self.max_tokens_edit.textChanged.connect(self._on_field_changed)
        self.temperature_edit = QLineEdit()
        self.temperature_edit.setPlaceholderText(t("llm.temperature_placeholder"))
        self.temperature_edit.textChanged.connect(self._on_field_changed)
        self.top_p_edit = QLineEdit()
        self.top_p_edit.setPlaceholderText(t("llm.top_p_placeholder"))
        self.top_p_edit.textChanged.connect(self._on_field_changed)
        self.proxy_combo = _ProxyCombo()
        self.proxy_combo.setEditable(True)
        self.proxy_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.proxy_edit = self.proxy_combo.lineEdit()
        self.proxy_combo.activated.connect(self._pick_proxy)
        self.proxy_edit.textEdited.connect(self._edit_proxy)
        self.proxy_edit.setPlaceholderText(t("llm.proxy_placeholder"))
        if not self.window_scope:
            self.proxy_edit.textChanged.connect(self._on_field_changed)
        self.proxy_edit.textEdited.connect(self._cli_connection_edited)

        self.adv_widget = QWidget()
        adv_grid = QGridLayout(self.adv_widget)
        adv_grid.setContentsMargins(0, 2, 0, 0)
        adv_grid.setHorizontalSpacing(10)
        adv_grid.setVerticalSpacing(10)
        adv_grid.addWidget(QLabel(t("llm.timeout_label")), 0, 0)
        adv_grid.addWidget(self.timeout_edit, 0, 1)
        adv_grid.addWidget(QLabel(t("llm.max_tokens_label")), 0, 2)
        adv_grid.addWidget(self.max_tokens_edit, 0, 3)
        adv_grid.addWidget(QLabel(t("llm.temperature_label")), 1, 0)
        adv_grid.addWidget(self.temperature_edit, 1, 1)
        adv_grid.addWidget(QLabel("Top P:"), 1, 2)
        adv_grid.addWidget(self.top_p_edit, 1, 3)
        adv_grid.addWidget(QLabel(t("llm.window_proxy" if self.window_scope else "llm.proxy_label")), 2, 0)
        adv_grid.addWidget(self.proxy_combo, 2, 1, 1, 3)
        self.token_limits = _TokenLimitsLabel()
        self.token_limits.setWordWrap(True)
        adv_grid.addWidget(self.token_limits, 3, 0, 1, 4)
        adv_grid.setColumnStretch(1, 1)
        adv_grid.setColumnStretch(3, 1)
        self.adv_widget.setVisible(False)
        right_layout.addWidget(self.adv_widget)

        right_layout.addStretch()
        content_layout.addWidget(self.editor_panel, 2)

        main_layout.addLayout(content_layout)

        # 底部按钮
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        main_layout.addWidget(button_box)

        # 填充列表
        self._populate_list()
        if not self.configs:
            self._update_source_fields(None)
            self.token_limits.hide()
            self.editor_panel.setEnabled(False)

    def _source_changed(self):
        config = self._current_config()
        if config is None:
            return
        cli = self.source_combo.currentData()
        if cli:
            prior_label = local_ai_cli.PROVIDERS.get(config.get('cli'))
            auto_name = t("llm.default_name", n=self.configs.index(config) + 1)
            if not config.get('name') or config['name'] in (auto_name, prior_label):
                self.name_edit.setText(local_ai_cli.PROVIDERS[cli])
            config['cli'] = cli
        else:
            config.pop('cli', None)
        self.timeout_edit.blockSignals(True)
        self.timeout_edit.setText(str(local_ai_cli.cli_timeout(config) if cli else config.get('timeout', 30)))
        self.timeout_edit.blockSignals(False)
        self._restore_number_edits(config)
        self._update_source_fields(cli)
        self._update_token_limits()

    def _pick_proxy(self, index):
        value = self.proxy_combo.itemData(index) or ''
        self.proxy_edit.setText(value)
        self._edit_proxy(value)
        self._cli_connection_edited()

    def _edit_proxy(self, value):
        if self.window_scope:
            self.window_proxy_changed = True
            self.window_proxy = value

    def _profile_proxy(self, cfg):
        if self.window_scope and self.window_proxy is not None:
            return self.window_proxy
        return cfg.get('proxy') or self.legacy_proxy

    def _cli_connection_edited(self):
        cli = self.source_combo.currentData()
        if cli:
            self._update_source_fields(cli, load_options=False)

    def _select_cli_model(self, index):
        self.cli_model.setText(self.cli_model_combo.itemData(index) or '')
        self._cli_options_changed()

    def _receive_model_choices(self, cli, choices):
        self._model_choices[cli] = choices
        if self.source_combo.currentData() == cli:
            for model in choices:
                if model and self.cli_model_combo.findData(model) < 0:
                    self.cli_model_combo.addItem(model, model)

    def _fill_model_choices(self, cli, selected):
        combo = self.cli_model_combo
        saved = [cfg.get('cli_options', {}).get(cli, {}).get('model', '') for cfg in self.configs]
        choices = dict.fromkeys([*self._model_choices.get(cli, []), *saved, selected])
        combo.clear()
        combo.addItem(t('llm.cli_default'), '')
        for model in choices:
            if model:
                combo.addItem(model, model)
        combo.setCurrentIndex(max(0, combo.findData(selected)))
        self.cli_model.setText(selected)

    def _load_model_choices(self, cli, selected):
        if cli not in self._model_choices:
            if cli == 'gemini':
                self._model_choices[cli] = ['auto']
                def discover():
                    choices = local_ai_cli.model_choices(cli)
                    try:
                        self._models_loaded.emit(cli, list(dict.fromkeys(['auto', *choices])))
                    except RuntimeError:
                        pass  # Dialog already closed.
                threading.Thread(target=discover, daemon=True).start()
            else:
                self._model_choices[cli] = local_ai_cli.model_choices(cli)
        self._fill_model_choices(cli, selected)

    def _cli_options_changed(self):
        config = self._current_config()
        cli = self.source_combo.currentData()
        if config and cli:
            config['cli_options'] = {**config.get('cli_options', {}), cli: {
                'model': self.cli_model.text().strip(), 'effort': self.cli_effort.currentData() or ''}}
            self._update_source_fields(cli, load_options=False)

    def _update_token_limits(self):
        config = self._current_config()
        if not config or config.get('cli'):
            self.token_limits.hide()
            return
        self.token_limits.show()
        if (config['_id'], 'max_tokens') in self._invalid_numbers:
            self.token_limits.setText(t('llm.positive_integer'))
            return
        host = model_limits.api_host(self.api_base_edit.text())
        model = self.model_edit.text()
        limit = config.get('max_tokens')
        self.token_limits.setText(t(
            'llm.token_limits', git=model_limits.git_limit(host, model, limit),
            completion=model_limits.completion_limit(host, model, limit)))

    def _update_source_fields(self, cli, load_options=True):
        self.source_form.setRowVisible(self.cli_model_combo, bool(cli))
        self.source_form.setRowVisible(self.cli_effort, bool(local_ai_cli.EFFORTS.get(cli)))
        if cli and load_options:
            settings = self._current_config().get('cli_options', {}).get(cli, {})
            self._load_model_choices(cli, settings.get('model', ''))
            self.cli_effort.clear()
            self.cli_effort.addItem(t("llm.cli_default"), '')
            for effort in local_ai_cli.EFFORTS.get(cli, ()):
                self.cli_effort.addItem(effort, effort)
            self.cli_effort.setCurrentIndex(max(0, self.cli_effort.findData(settings.get('effort', ''))))
        for field in self.api_fields:
            self.source_form.setRowVisible(field, not cli)
        grid = self.adv_widget.layout()
        for row, col in ((0, 2), (0, 3), (1, 0), (1, 1), (1, 2), (1, 3)):
            grid.itemAtPosition(row, col).widget().setVisible(not cli)
        self._cancel_cli_test()
        self.source_form.setRowVisible(self.cli_info, bool(cli))
        if cli:
            path = local_ai_cli.executable(cli)
            self.cli_status.setText(t("llm.cli_ready" if path else "llm.cli_missing", name=cli))
            self.cli_status.setToolTip(path or '')
            self.test_cli_btn.setEnabled(bool(path))

    def _cancel_cli_test(self):
        if self._cli_test_cancel is not None:
            self._cli_test_cancel.set()
            self._cli_test_cancel = None

    def _test_cli(self):
        cfg = self._current_config()
        if not cfg or not cfg.get('cli') or self._cli_test_cancel is not None:
            return
        provider = cfg['cli']
        timeout = local_ai_cli.cli_timeout(cfg)
        proxy = self._profile_proxy(cfg)
        options = cfg.get('cli_options')
        cancel = self._cli_test_cancel = threading.Event()
        self.test_cli_btn.setEnabled(False)
        self.cli_status.setText(t("llm.cli_testing"))

        def run():
            try:
                reply = local_ai_cli.generate(provider, "Reply with only OK. Use no tools.",
                                              cancel.is_set, timeout=timeout, proxy=proxy, options=options)
                message = t("llm.cli_verified" if reply.strip().casefold() == "ok" else "llm.cli_failed", name=provider)
            except Exception as exc:
                message = str(exc)
            if not cancel.is_set():
                try:
                    self._cli_test_finished.emit(cancel, message)
                except RuntimeError:
                    pass  # The parent window was destroyed during the request.

        threading.Thread(target=run, daemon=True).start()

    def _finish_cli_test(self, cancel, message):
        if cancel is self._cli_test_cancel:
            self._cli_test_cancel = None
            self.cli_status.setText(message)
            self.test_cli_btn.setEnabled(True)

    def _toggle_advanced(self, checked):
        """展开/折叠高级参数区"""
        self.adv_toggle.setText(("▾ " if checked else "▸ ") + t("llm.advanced"))
        self.adv_widget.setVisible(checked)

    def _apply_style(self):
        c = self._theme
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {c['bg_dark']};
                color: {c['text']};
            }}
            QLabel {{
                color: {c['text_dim']};
            }}
            QLabel#sectionLabel {{
                color: {c['text_dim']};
                font-weight: 600;
            }}
            QLineEdit {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 6px;
                padding: 7px 10px;
                color: {c['text']};
                selection-background-color: {c['accent']};
            }}
            QLineEdit:focus {{
                border-color: {c['accent']};
            }}
            QListWidget {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 6px;
                padding: 4px;
                color: {c['text']};
                outline: none;
            }}
            QListWidget::item {{
                padding: 7px 8px;
                border-radius: 4px;
            }}
            QListWidget::item:hover {{
                background-color: {c['bg_light']};
            }}
            QListWidget::item:selected {{
                background-color: {c['accent']};
                color: #ffffff;
            }}
            QPushButton {{
                background-color: {c['bg_lighter']};
                border: none;
                border-radius: 6px;
                padding: 7px 16px;
                color: {c['text']};
            }}
            QPushButton:hover {{
                background-color: {c['bg_hover']};
            }}
            QPushButton:pressed {{
                background-color: {c['bg_light']};
            }}
            QPushButton:disabled {{
                color: {c['text_dim']};
            }}
            QPushButton#iconBtn {{
                background: transparent;
                padding: 0;
                min-width: 26px;
                max-width: 26px;
                min-height: 26px;
                max-height: 26px;
                font-size: 15px;
                color: {c['text_dim']};
            }}
            QPushButton#iconBtn:hover {{
                background-color: {c['bg_lighter']};
                color: {c['text']};
            }}
            QPushButton#linkBtn {{
                background: transparent;
                border: 1px solid {c['border']};
                padding: 5px 10px;
                color: {c['text_dim']};
            }}
            QPushButton#linkBtn:hover {{
                background: transparent;
                border-color: {c['accent']};
                color: {c['text']};
            }}
            QPushButton[roleChip="true"] {{
                background: transparent;
                border: 1px solid {c['border']};
                border-radius: 13px;
                padding: 4px 14px;
                color: {c['text_dim']};
            }}
            QPushButton[roleChip="true"]:hover {{
                background: transparent;
                border-color: {c['accent']};
                color: {c['text']};
            }}
            QPushButton[roleChip="true"]:checked {{
                background-color: {c['accent']};
                border-color: {c['accent']};
                color: #ffffff;
            }}
            QPushButton#advToggle {{
                background: transparent;
                border: none;
                padding: 2px 0;
                color: {c['text_dim']};
                text-align: left;
                font-weight: 600;
            }}
            QPushButton#advToggle:hover {{
                background: transparent;
                color: {c['text']};
            }}
            QDialogButtonBox QPushButton {{
                min-width: 72px;
            }}
            QDialogButtonBox QPushButton:default {{
                background-color: {c['accent']};
                color: #ffffff;
            }}
            QDialogButtonBox QPushButton:default:hover {{
                background-color: {c['accent_hover']};
            }}
        """)

    def _item_label(self, config) -> str:
        """列表项文字：名字 + 角色标记（默认/补全/Git）。"""
        name = config.get('name', t("llm.unnamed"))
        try:
            idx = self.configs.index(config)
        except ValueError:
            idx = -1
        tags = []
        if idx == self.default_index:
            tags.append('★' + t("llm.tag_default"))
        if config.get('for_completion'):
            tags.append('✎' + t("llm.tag_completion"))
        if config.get('for_git'):
            tags.append('⎇' + t("llm.tag_git"))
        return f"{name}   [{'  '.join(tags)}]" if tags else name

    def _populate_list(self):
        self.config_list.clear()
        for config in self.configs:
            item = QListWidgetItem(self._item_label(config))
            item.setData(Qt.ItemDataRole.UserRole, config.get('_id'))
            self.config_list.addItem(item)
        if self.configs:
            self.config_list.setCurrentRow(0)

    def _current_config(self):
        """获取当前选中的配置（无选中返回 None）"""
        row = self.config_list.currentRow()
        item = self.config_list.item(row) if row >= 0 else None
        cid = item.data(Qt.ItemDataRole.UserRole) if item else None
        return self._get_config_by_id(cid) if cid else None

    def _refresh_list_labels(self):
        """就地刷新列表项文字（不重建列表，避免选中态跳动）"""
        for i in range(self.config_list.count()):
            item = self.config_list.item(i)
            config = self._get_config_by_id(item.data(Qt.ItemDataRole.UserRole))
            if config:
                item.setText(self._item_label(config))

    def _on_default_chip(self, checked):
        """默认角色唯一且必须存在：点选其他配置可转移，不可直接取消"""
        config = self._current_config()
        if not config:
            self.default_chip.setChecked(False)
            return
        idx = self.configs.index(config)
        if idx != self.default_index:
            self.default_index = idx
        self.default_chip.setChecked(True)
        self._refresh_list_labels()

    def _on_role_chip(self, role_key, checked):
        """补全/Git 角色独占指派；取消勾选则回退到默认配置"""
        config = self._current_config()
        if not config:
            return
        for c in self.configs:
            c.pop(role_key, None)
        if checked:
            config[role_key] = True
        self._refresh_list_labels()

    def _on_selection_changed(self, row):
        if self._closing:
            return
        if 0 <= row < self.config_list.count():
            item = self.config_list.item(row)
            cid = item.data(Qt.ItemDataRole.UserRole) if item else None
            config = self._get_config_by_id(cid) if cid else None
            if config:
                # 阻止信号以避免循环更新
                self._block_signals(True)
                cli = config.get('cli', '')
                self.source_combo.setCurrentIndex(max(0, self.source_combo.findData(cli)))
                self._update_source_fields(cli)
                self.name_edit.setText(config.get('name', ''))
                for field, edit in (('api_base', self.api_base_edit),
                                    ('api_key', self.api_key_edit),
                                    ('model', self.model_edit)):
                    value = config.get(field)
                    edit.setText(value if isinstance(value, str) else '')
                self.timeout_edit.setText(str(local_ai_cli.cli_timeout(config) if cli else config.get('timeout', 30)))
                self.max_tokens_edit.setText(str(config.get('max_tokens', 4096)))
                self.temperature_edit.setText(str(config.get('temperature', 1.0)))
                self.top_p_edit.setText(str(config.get('top_p', 1.0)))
                self._restore_number_edits(config)
                self._update_token_limits()
                self.proxy_edit.setText(self._profile_proxy(config) or '')
                # 同步角色胶囊状态（chips 只连 clicked，setChecked 不会触发回调）
                idx = self.configs.index(config)
                self.default_chip.setChecked(idx == self.default_index)
                self.completion_chip.setChecked(bool(config.get('for_completion')))
                self.git_chip.setChecked(bool(config.get('for_git')))
                self._block_signals(False)
                self.editor_panel.setEnabled(True)
                return
        # 清空编辑区
        self._block_signals(True)
        self._clear_edit_fields()
        self._block_signals(False)
        self._update_source_fields(None)
        self.token_limits.hide()
        self.editor_panel.setEnabled(False)

    def _block_signals(self, block):
        """阻止或恢复编辑控件的信号"""
        self.name_edit.blockSignals(block)
        self.source_combo.blockSignals(block)
        self.api_base_edit.blockSignals(block)
        self.api_key_edit.blockSignals(block)
        self.model_edit.blockSignals(block)
        self.timeout_edit.blockSignals(block)
        self.max_tokens_edit.blockSignals(block)
        self.temperature_edit.blockSignals(block)
        self.top_p_edit.blockSignals(block)
        self.proxy_edit.blockSignals(block)

    def _clear_edit_fields(self):
        """清空编辑字段"""
        self.name_edit.clear()
        self.source_combo.setCurrentIndex(0)
        self.api_base_edit.clear()
        self.api_key_edit.clear()
        self.model_edit.clear()
        self.timeout_edit.clear()
        self.max_tokens_edit.clear()
        self.temperature_edit.clear()
        self.top_p_edit.clear()
        self.proxy_edit.clear()
        self.default_chip.setChecked(False)
        self.completion_chip.setChecked(False)
        self.git_chip.setChecked(False)

    def _on_name_changed(self, text):
        if self._closing:
            return
        row = self.config_list.currentRow()
        item = self.config_list.item(row) if row >= 0 else None
        cid = item.data(Qt.ItemDataRole.UserRole) if item else None
        config = self._get_config_by_id(cid) if cid else None
        if config:
            config['name'] = text
            # 更新列表显示（保留默认/补全/Git 标记）
            item.setText(self._item_label(config))

    def _number_fields(self, config):
        if config.get('cli'):
            yield 'cli_timeout', self.timeout_edit, 120, None
        else:
            yield 'timeout', self.timeout_edit, 30, None
            yield 'max_tokens', self.max_tokens_edit, 4096, None
            yield 'temperature', self.temperature_edit, 1.0, 2
            yield 'top_p', self.top_p_edit, 1.0, 1

    def _first_invalid_number(self):
        # Preserve drafts for inactive providers, but only validate fields
        # the user can see when saving the selected provider.
        for row, config in enumerate(self.configs):
            for key, edit, _, maximum in self._number_fields(config):
                if (config['_id'], key) in self._invalid_numbers:
                    return row, edit, maximum

    def _restore_number_edits(self, config):
        for key, edit, _, _ in self._number_fields(config):
            raw = self._invalid_numbers.get((config['_id'], key))
            if raw is not None:
                blocked = edit.blockSignals(True)
                edit.setText(raw)
                edit.blockSignals(blocked)

    def _on_field_changed(self):
        """同步当前编辑的字段到配置"""
        if self._closing:
            return
        row = self.config_list.currentRow()
        item = self.config_list.item(row) if row >= 0 else None
        cid = item.data(Qt.ItemDataRole.UserRole) if item else None
        config = self._get_config_by_id(cid) if cid else None
        if config:
            config['api_base'] = self.api_base_edit.text()
            config['api_key'] = self.api_key_edit.text()
            config['model'] = self.model_edit.text()
            for key, edit, default, maximum in self._number_fields(config):
                raw = edit.text()
                field = (cid, key)
                try:
                    value = type(default)(raw) if raw else default
                    if not (0 <= value <= maximum if maximum else value > 0):
                        raise ValueError
                except ValueError:
                    # Preserve unfinished edits across profile changes. Never
                    # write an invalid value that invalidates the whole list.
                    self._invalid_numbers[field] = raw
                else:
                    self._invalid_numbers.pop(field, None)
                    config[key] = value
            if not self.window_scope:
                config['proxy'] = self.proxy_edit.text()
            self._update_token_limits()

    def _toggle_api_key_visibility(self):
        """切换 API Key 的显示/隐藏"""
        self._api_key_visible = not self._api_key_visible
        if self._api_key_visible:
            self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Normal)
            self.toggle_key_btn.setText(t("llm.hide_key"))
        else:
            self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.toggle_key_btn.setText(t("llm.show_key"))

    def _append_config(self, config):
        if not self.configs:
            self.default_index = 0
        cid = self._next_config_id()
        config['_id'] = cid
        self.configs.append(config)
        self._config_map[cid] = config
        item = QListWidgetItem(self._item_label(config))
        item.setData(Qt.ItemDataRole.UserRole, cid)
        self.config_list.addItem(item)

    def _add_config(self):
        self._append_config(dict(self.DEFAULT_CONFIG, name=t("llm.default_name", n=len(self.configs) + 1)))
        self.config_list.setCurrentRow(len(self.configs) - 1)

    def _delete_config(self):
        row = self.config_list.currentRow()
        item = self.config_list.item(row) if row >= 0 else None
        cid = item.data(Qt.ItemDataRole.UserRole) if item else None
        config = self._get_config_by_id(cid) if cid else None
        if config and config in self.configs:
            name = config.get('name') or t("llm.unnamed")
            ret = QMessageBox.question(
                self, t("llm.delete_confirm_title"),
                t("llm.delete_confirm", name=name),
                action=t("preset.delete"), danger=True)
            if ret != QMessageBox.StandardButton.Yes:
                return
            config_index = self.configs.index(config)
            self.configs.remove(config)
            self._invalid_numbers = {k: v for k, v in self._invalid_numbers.items() if k[0] != cid}
            if cid in self._config_map:
                del self._config_map[cid]
            self.config_list.takeItem(row)
            # 调整默认索引
            if self.default_index == config_index:
                self.default_index = 0 if self.configs else -1
            elif self.default_index > config_index:
                self.default_index -= 1
            # 重新填充列表以更新默认标记
            self._populate_list()

    def _copy_as_json(self):
        """将当前选中的配置复制为 JSON 到剪贴板"""
        row = self.config_list.currentRow()
        item = self.config_list.item(row) if row >= 0 else None
        cid = item.data(Qt.ItemDataRole.UserRole) if item else None
        config = self._get_config_by_id(cid) if cid else None
        if not config:
            QMessageBox.warning(self, t("llm.config_title"), t("llm.select_first"))
            return
        # 同步当前编辑内容后再导出
        self._on_field_changed()
        export = self._saved_profile(config)
        text = json.dumps(export, ensure_ascii=False, indent=2)
        QApplication.clipboard().setText(text)
        notify(self, t("llm.copy_done"))

    @staticmethod
    def _sanitize_cli_options(options):
        if not isinstance(options, dict):
            return {}
        clean = {}
        for cli, settings in options.items():
            if cli not in local_ai_cli.PROVIDERS or not isinstance(settings, dict):
                continue
            values = {k: v for k, v in settings.items() if k in ('model', 'effort') and isinstance(v, str)}
            if 'effort' in values and values['effort'] not in local_ai_cli.EFFORTS.get(cli, ()):
                values['effort'] = ''
            clean[cli] = values
        return clean

    def _sanitize_config(self, raw):
        """将任意 dict 规范化为合法的配置（基于默认模板，做类型转换）"""
        config = self.DEFAULT_CONFIG.copy()
        if isinstance(raw.get('cli'), str) and raw['cli'] in local_ai_cli.PROVIDERS:
            config['cli'] = raw['cli']
            if isinstance(raw.get('cli_timeout'), int) and raw['cli_timeout'] > 0:
                config['cli_timeout'] = raw['cli_timeout']
            options = raw.get('cli_options')
            if isinstance(options, dict):
                config['cli_options'] = self._sanitize_cli_options(options)
        # 名称
        name = str(raw.get('name', '')).strip()
        if name:
            config['name'] = name
        # 字符串字段
        for key in ('api_base', 'api_key', 'model', 'proxy'):
            if key in raw and raw[key] is not None:
                config[key] = str(raw[key])
        # 整数字段
        for key, default in (('timeout', 30), ('max_tokens', 4096)):
            try:
                value = int(raw[key]) if raw.get(key) not in (None, '') else default
                config[key] = value if value > 0 else default
            except (ValueError, TypeError, OverflowError):
                config[key] = default
        # 浮点字段（带范围限制）
        try:
            temp = float(raw['temperature']) if raw.get('temperature') not in (None, '') else 1.0
            config['temperature'] = max(0.0, min(2.0, temp))
        except (ValueError, TypeError):
            config['temperature'] = 1.0
        try:
            top_p = float(raw['top_p']) if raw.get('top_p') not in (None, '') else 1.0
            config['top_p'] = max(0.0, min(1.0, top_p))
        except (ValueError, TypeError):
            config['top_p'] = 1.0
        return config

    def _paste_as_json(self):
        """从剪贴板的 JSON 导入配置（支持单个对象或列表）"""
        text = QApplication.clipboard().text().strip()
        if not text:
            QMessageBox.warning(self, t("llm.paste_failed"), t("llm.clipboard_empty"))
            return
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            QMessageBox.warning(self, t("llm.paste_failed"), t("llm.invalid_json"))
            return
        # 接受单个对象或对象列表
        if isinstance(data, dict):
            items = [data]
        elif isinstance(data, list):
            items = [d for d in data if isinstance(d, dict)]
        else:
            items = []
        if not items:
            QMessageBox.warning(self, t("llm.paste_failed"), t("llm.invalid_config"))
            return
        for raw in items:
            self._append_config(self._sanitize_config(raw))
        self.config_list.setCurrentRow(len(self.configs) - 1)
        notify(self, t("llm.paste_done", n=len(items)))

    def _on_rows_moved(self, parent, start, end, destination, row):
        """拖拽排序后同步 configs 列表顺序"""
        if self._closing:
            return
        # 记录当前默认配置的 ID
        default_config_id = None
        if 0 <= self.default_index < len(self.configs):
            default_config_id = self.configs[self.default_index].get('_id')
        # 根据 item 的新顺序重新排列 configs 列表
        new_configs = []
        for i in range(self.config_list.count()):
            item = self.config_list.item(i)
            cid = item.data(Qt.ItemDataRole.UserRole)
            config = self._get_config_by_id(cid) if cid else None
            if config:
                new_configs.append(config)
        self.configs = new_configs
        # 更新默认索引
        if default_config_id:
            for i, c in enumerate(self.configs):
                if c.get('_id') == default_config_id:
                    self.default_index = i
                    break
        # 就地刷新标签即可；clear+重建会闪烁且把选中重置到第 0 行
        self._refresh_list_labels()

    def accept(self):
        """重写 accept 方法，确保当前编辑在关闭前被保存"""
        invalid = self._first_invalid_number()
        if invalid:
            row, edit, maximum = invalid
            self.config_list.setCurrentRow(row)
            self.adv_toggle.setChecked(True)
            edit.setFocus()
            edit.selectAll()
            hint = t("llm.number_range", maximum=maximum) if maximum else t("llm.positive_integer")
            QMessageBox.warning(self, t("llm.config_title"), hint)
            return
        if self.window_proxy_changed:
            try:
                self.window_proxy = proxy_settings.proxy_url(self.window_proxy)
            except ValueError as exc:
                QMessageBox.warning(self, t("llm.window_proxy"), str(exc))
                return
        if self.save_settings is not None:
            if not self.save_settings(self):
                return
        elif self.window_proxy_changed:
            if not proxy_settings.remember(self.window_proxy):
                QMessageBox.warning(self, t("llm.window_proxy"), t("llm.proxy_save_failed"))
                return
        self._closing = True
        super().accept()

    @staticmethod
    def _saved_profile(config):
        if config.get('cli'):
            return {k: config[k] for k in ('name', 'cli', 'for_git', 'for_completion', 'proxy', 'timeout', 'cli_timeout', 'cli_options') if k in config}
        return {k: v for k, v in config.items() if k != '_id'}

    def get_configs(self) -> list:
        return [{k: v for k, v in c.items() if k != '_id'} for c in self.configs]

    def get_default_index(self) -> int:
        """获取默认配置索引"""
        return self.default_index if self.default_index >= 0 else 0


class DirectoryHistoryDialog(QDialog):
    """快速启动路径管理对话框"""

    def __init__(self, directories: list, parent=None, theme: dict = None):
        super().__init__(parent)
        self._theme = _theme_palette(theme)
        self.directories = directories.copy()  # 复制列表
        self.setWindowTitle(t("dirhistory.title"))
        self.setMinimumSize(600, 400)
        self._setup_ui()
        self._apply_style()

    def _setup_ui(self):
        # 主布局
        main_layout = QVBoxLayout(self)

        # 说明文字
        hint_label = QLabel(t("dirhistory.hint"))
        hint_label.setStyleSheet(f"color: {self._theme['text_dim']}; margin-bottom: 8px;")
        main_layout.addWidget(hint_label)

        # 内容区域（水平布局）
        content_layout = QHBoxLayout()

        # 左侧：目录列表
        left_layout = QVBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(t("dirhistory.search"))
        # The animated built-in clear button can outlive this short-lived dialog
        # while PyQt is delivering deferred animation events on Linux.
        clear_icon = self.search_input.style().standardIcon(QStyle.StandardPixmap.SP_LineEditClearButton)
        self.clear_search = self.search_input.addAction(clear_icon, QLineEdit.ActionPosition.TrailingPosition)
        self.clear_search.setText(t("log.clear"))
        self.clear_search.setVisible(False)
        self.clear_search.triggered.connect(self.search_input.clear)
        left_layout.addWidget(self.search_input)

        self.dir_list = QListWidget()
        self.dir_list.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.dir_list.currentRowChanged.connect(self._on_selection_changed)
        left_layout.addWidget(self.dir_list)
        self.search_input.textChanged.connect(self._filter_directories)
        self.no_results = QLabel(t("editor.search_no_results"))
        self.no_results.hide()
        left_layout.addWidget(self.no_results)

        content_layout.addLayout(left_layout, 3)

        # 右侧：操作按钮
        right_layout = QVBoxLayout()
        right_layout.addStretch()

        self.add_btn = QPushButton(t("dirhistory.add"))
        self.add_btn.clicked.connect(self._add_directory)
        right_layout.addWidget(self.add_btn)

        self.delete_btn = QPushButton(t("dirhistory.delete"))
        self.delete_btn.clicked.connect(self._delete_directory)
        right_layout.addWidget(self.delete_btn)

        right_layout.addSpacing(20)

        self.up_btn = QPushButton(t("dirhistory.move_up"))
        self.up_btn.clicked.connect(lambda: self._move_selected(-1))
        right_layout.addWidget(self.up_btn)

        self.down_btn = QPushButton(t("dirhistory.move_down"))
        self.down_btn.clicked.connect(lambda: self._move_selected(1))
        right_layout.addWidget(self.down_btn)

        right_layout.addStretch()

        content_layout.addLayout(right_layout, 1)

        main_layout.addLayout(content_layout)

        # 底部按钮
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        main_layout.addWidget(button_box)

        # 填充列表
        self._populate_list()
        self._update_buttons()

    def _apply_style(self):
        c = self._theme
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {c['bg_dark']};
                color: {c['text']};
            }}
            QLabel {{
                color: {c['text_dim']};
            }}
            QLineEdit, QListWidget {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                color: {c['text']};
                padding: 4px;
            }}
            QListWidget::item {{
                padding: 6px;
                border-radius: 3px;
            }}
            QListWidget::item:selected {{
                background-color: {c['accent']};
                color: #ffffff;
            }}
            QPushButton {{
                background-color: {c['bg_lighter']};
                border: none;
                border-radius: 4px;
                padding: 8px 16px;
                color: {c['text']};
                min-width: 80px;
            }}
            QPushButton:hover {{
                background-color: {c['bg_hover']};
            }}
            QPushButton:disabled {{
                background-color: {c['bg_light']};
                color: {c['text_dim']};
            }}
        """)

    @staticmethod
    def _make_dir_item(dir_path):
        # 显示目录名和完整路径
        dir_name = os.path.basename(dir_path) or dir_path
        item = QListWidgetItem(f"📁 {dir_name}")
        item.setToolTip(dir_path)
        item.setData(Qt.ItemDataRole.UserRole, dir_path)
        return item

    def _populate_list(self):
        self.dir_list.clear()
        for dir_path in self.directories:
            self.dir_list.addItem(self._make_dir_item(dir_path))
        if self.directories:
            self.dir_list.setCurrentRow(0)

    def _sync_row(self, row):
        """把第 row 行的显示同步为 self.directories[row]（就地，不重建列表）"""
        dir_path = self.directories[row]
        item = self.dir_list.item(row)
        dir_name = os.path.basename(dir_path) or dir_path
        item.setText(f"📁 {dir_name}")
        item.setToolTip(dir_path)
        item.setData(Qt.ItemDataRole.UserRole, dir_path)

    def _visible_neighbor(self, row, step):
        row += step
        while 0 <= row < self.dir_list.count():
            if not self.dir_list.isRowHidden(row):
                return row
            row += step
        return -1

    def _filter_directories(self):
        self.clear_search.setVisible(bool(self.search_input.text()))
        words = self.search_input.text().casefold().split()
        for row, path in enumerate(self.directories):
            text = path.casefold()
            self.dir_list.setRowHidden(row, not all(word in text for word in words))
        first = self._visible_neighbor(-1, 1)
        current = self.dir_list.currentRow()
        if current < 0 or self.dir_list.isRowHidden(current):
            self.dir_list.setCurrentRow(first)
        self.no_results.setVisible(bool(words) and first < 0)
        self._update_buttons()

    def keyPressEvent(self, event):
        if self.search_input.hasFocus() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.dir_list.setFocus()
            event.accept()
            return
        super().keyPressEvent(event)

    def _on_selection_changed(self, row):
        self._update_buttons()

    def _update_buttons(self):
        row = self.dir_list.currentRow()
        selected = row >= 0 and not self.dir_list.isRowHidden(row)
        self.delete_btn.setEnabled(selected)
        self.up_btn.setEnabled(selected and self._visible_neighbor(row, -1) >= 0)
        self.down_btn.setEnabled(selected and self._visible_neighbor(row, 1) >= 0)

    def _add_directory(self):
        dir_path = QFileDialog.getExistingDirectory(
            self,
            t("dirhistory.select_dir"),
            str(Path.home())
        )
        if dir_path:
            # 检查是否已存在
            if dir_path in self.directories:
                QMessageBox.information(self, t("dirhistory.already_exists_title"), t("dirhistory.already_exists"))
                row = self.directories.index(dir_path)
            else:
                self.directories.insert(0, dir_path)
                self.dir_list.insertItem(0, self._make_dir_item(dir_path))
                row = 0
                self._filter_directories()
            if self.dir_list.isRowHidden(row):
                self.search_input.clear()
            self.dir_list.setCurrentRow(row)

    def _delete_directory(self):
        row = self.dir_list.currentRow()
        if 0 <= row < len(self.directories):
            dir_path = self.directories[row]
            reply = QMessageBox.question(
                self, t("dirhistory.confirm_delete_title"),
                t("dirhistory.confirm_delete_msg", path=dir_path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                action=t("quick_launch.remove"), danger=True,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.directories.pop(row)
                self.dir_list.takeItem(row)
                neighbor = self._visible_neighbor(row - 1, 1)
                if neighbor < 0:
                    neighbor = self._visible_neighbor(row, -1)
                self.dir_list.setCurrentRow(neighbor)
                self._filter_directories()

    def _move_selected(self, step):
        row = self.dir_list.currentRow()
        if row < 0:
            return
        target = self._visible_neighbor(row, step)
        if target >= 0:
            paths = self.directories
            paths[row], paths[target] = paths[target], paths[row]
            self._sync_row(row)
            self._sync_row(target)
            self.dir_list.setCurrentRow(target)

    def get_directories(self):
        return self.directories

    def accept(self):
        """重写accept方法，关闭前先隐藏防止闪烁"""
        self.setWindowOpacity(0)
        super().accept()

    def reject(self):
        """重写reject方法，关闭前先隐藏防止闪烁"""
        self.setWindowOpacity(0)
        super().reject()


class _ShortcutCaptureButton(QPushButton):
    """显示一个快捷键；点击后进入录制态，按下组合键即捕获。

    - 单独的修饰键会被忽略，直到按下真正的主键。
    - Backspace / Delete 清空该项。
    - Esc 取消本次录制，保留原值。
    """
    captured = pyqtSignal(str)  # 发出新的键序列（"" 表示清空）

    _MOD_KEYS = (Qt.Key.Key_Control, Qt.Key.Key_Shift, Qt.Key.Key_Alt, Qt.Key.Key_Meta)

    def __init__(self, seq="", parent=None):
        super().__init__(parent)
        self._seq = seq or ""
        self._recording = False
        self.setCheckable(True)
        self.setMinimumWidth(180)
        self.clicked.connect(self._toggle_record)
        self._refresh()

    def sequence(self):
        return self._seq

    def set_sequence(self, seq):
        self._seq = seq or ""
        self._refresh()

    def _toggle_record(self):
        if self.isChecked():
            self._recording = True
            self.setText(t("shortcuts.recording"))
            self.grabKeyboard()
        else:
            self._stop_record()

    def _stop_record(self):
        self._recording = False
        self.setChecked(False)
        self.releaseKeyboard()
        self._refresh()

    def _refresh(self):
        if self._recording:
            return
        if self._seq:
            self.setText(QKeySequence(self._seq).toString(
                QKeySequence.SequenceFormat.NativeText))
        else:
            self.setText(t("shortcuts.unset"))

    def event(self, event):
        if getattr(self, "_recording", False):
            if event.type() == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event.type() == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                # QWidget normally uses these to move focus before keyPressEvent.
                self.keyPressEvent(event)
                return True
        return super().event(event)

    def keyPressEvent(self, event):
        if not self._recording:
            super().keyPressEvent(event)
            return
        key = event.key()
        if key in self._MOD_KEYS:
            return  # 等待主键
        if key == Qt.Key.Key_Escape and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            self._stop_record()
            return
        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self._seq = ""
            self._stop_record()
            self.captured.emit("")
            return
        mods = event.modifiers()
        if key == Qt.Key.Key_Backtab:
            key = Qt.Key.Key_Tab
            mods |= Qt.KeyboardModifier.ShiftModifier
        seq_text = QKeySequence(key | int(mods.value)).toString()
        if seq_text:
            self._seq = seq_text
            self._stop_record()
            self.captured.emit(self._seq)

    def focusOutEvent(self, event):
        if self._recording:
            self._stop_record()
        super().focusOutEvent(event)


class ShortcutSettingsDialog(QDialog):
    """键盘快捷键自定义对话框。

    specs: [(action_id, default_seq, label_key, slot_name), ...]
    current: {action_id: 当前生效的键序列}
    """

    def __init__(self, specs, current, parent=None, theme: dict = None, number_modifier=DEFAULT_NUMBER_MODIFIER):
        super().__init__(parent)
        self._theme = _theme_palette(theme)
        self._number_modifier = number_modifier
        self._specs = list(specs)
        self._defaults = {s[0]: s[1] for s in self._specs}
        self._labels = {s[0]: t(s[2]) for s in self._specs}
        self._seqs = {s[0]: current.get(s[0], s[1]) for s in self._specs}
        self._buttons = {}
        self.setWindowTitle(t("shortcuts.dialog_title"))
        self._setup_ui()
        self._apply_style()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        hint = QLabel(t("shortcuts.hint"))
        hint.setWordWrap(True)
        hint.setObjectName("scHint")
        layout.addWidget(hint)

        number_row = QHBoxLayout()
        number_label = QLabel(t("shortcuts.number_windows"))
        self.number_combo = QComboBox()
        number_label.setBuddy(self.number_combo)
        for modifier in NUMBER_MODIFIERS:
            if modifier:
                label = QKeySequence(f"{modifier}+1").toString(QKeySequence.SequenceFormat.NativeText) + "–9"
                if modifier == "Meta" and sys.platform != "darwin":
                    label = ("Win" if sys.platform == "win32" else "Super") + "+1–9"
            else:
                label = t("shortcuts.unset")
            self.number_combo.addItem(label, modifier)
        self.number_combo.setCurrentIndex(self.number_combo.findData(self._number_modifier))
        number_row.addWidget(number_label, 1)
        number_row.addWidget(self.number_combo)
        layout.addLayout(number_row)
        self.number_conflicts = QLabel()
        self.number_conflicts.setWordWrap(True)
        layout.addWidget(self.number_conflicts)
        self.number_combo.currentIndexChanged.connect(self._update_number_conflicts)
        self._update_number_conflicts()

        # 表头
        header = QHBoxLayout()
        h_action = QLabel(t("shortcuts.col_action"))
        h_action.setObjectName("scHeader")
        h_seq = QLabel(t("shortcuts.col_shortcut"))
        h_seq.setObjectName("scHeader")
        header.addWidget(h_action, 1)
        header.addWidget(h_seq, 0)
        layout.addLayout(header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        rows = QWidget()
        rows_layout = QVBoxLayout(rows)
        rows_layout.setContentsMargins(0, 0, 0, 0)
        # 每个操作一行
        for action_id, _default, label_key, _slot in self._specs:
            row = QHBoxLayout()
            name = QLabel(t(label_key))
            name.setObjectName("scName")
            btn = _ShortcutCaptureButton(self._seqs.get(action_id, ""))
            btn.captured.connect(lambda seq, a=action_id: self._on_captured(a, seq))
            self._buttons[action_id] = btn
            row.addWidget(name, 1)
            row.addWidget(btn, 0)
            rows_layout.addLayout(row)

        rows_layout.addStretch(1)
        scroll.setWidget(rows)
        layout.addWidget(scroll, 1)
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width(), max(480, rows.sizeHint().width() + 60)),
                    min(720, int(screen.height() * 0.85)))

        # 底部按钮
        btn_row = QHBoxLayout()
        reset_btn = QPushButton(t("shortcuts.reset_all"))
        reset_btn.setObjectName("scReset")
        reset_btn.clicked.connect(self._reset_all)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        cancel_btn = QPushButton(t("shortcuts.cancel"))
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton(t("shortcuts.save"))
        save_btn.setObjectName("scSave")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    def _on_captured(self, action_id, seq):
        # 冲突检测：与其它操作重复则警告并还原
        if seq:
            for other_id, other_seq in self._seqs.items():
                if other_id != action_id and other_seq and QKeySequence(other_seq) == QKeySequence(seq):
                    QMessageBox.warning(
                        self, t("shortcuts.dialog_title"),
                        t("shortcuts.conflict",
                          seq=QKeySequence(seq).toString(QKeySequence.SequenceFormat.NativeText),
                          action=self._labels.get(other_id, other_id)))
                    self._buttons[action_id].set_sequence(self._seqs.get(action_id, ""))
                    return
        self._seqs[action_id] = seq
        self._update_number_conflicts()

    def _update_number_conflicts(self):
        modifier = self.number_combo.currentData()
        numbers = {QKeySequence(f"{modifier}+{n}").toString() for n in range(1, 10)} if modifier else set()
        conflicts = []
        for action, seq in self._seqs.items():
            if seq and QKeySequence(seq).toString() in numbers:
                keys = QKeySequence(seq).toString(QKeySequence.SequenceFormat.NativeText)
                conflicts.append(t("shortcuts.conflict", seq=keys, action=self._labels[action]))
        self.number_conflicts.setText("\n".join(conflicts))
        self.number_conflicts.setVisible(bool(conflicts))

    def _reset_all(self):
        for action_id, default_seq in self._defaults.items():
            self._seqs[action_id] = default_seq
            self._buttons[action_id].set_sequence(default_seq)
        self.number_combo.setCurrentIndex(self.number_combo.findData(DEFAULT_NUMBER_MODIFIER))
        self._update_number_conflicts()

    def get_shortcuts(self):
        return dict(self._seqs)

    def _apply_style(self):
        c = self._theme
        self.setStyleSheet(f"""
            QDialog {{ background-color: {c['bg_dark']}; color: {c['text']}; }}
            QLabel {{ color: {c['text']}; }}
            QLabel#scHint {{ color: {c['text_dim']}; }}
            QLabel#scHeader {{ color: {c['text_dim']}; font-weight: bold; }}
            QLabel#scName {{ color: {c['text']}; }}
            QPushButton {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                padding: 6px 12px;
                color: {c['text']};
            }}
            QPushButton:hover {{ border-color: {c['accent']}; }}
            QPushButton:checked {{
                background-color: {c['accent']};
                border-color: {c['accent']};
                color: white;
            }}
            QPushButton#scSave {{
                background-color: {c['accent']};
                color: white;
                border: none;
            }}
            QPushButton#scSave:hover {{ background-color: {c['accent_hover']}; }}
            QPushButton#scReset {{ background-color: {c['bg_lighter']}; border: none; }}
            QPushButton#scReset:hover {{ background-color: {c['bg_hover']}; }}
        """)


class ShortcutCheatSheetDialog(QDialog):
    """快捷键速查表（只读、可搜索、非模态）。

    groups: [(分组标题, [(快捷键显示文本, 描述), ...]), ...]
    键位文本由调用方按平台原生格式渲染好——「全局」组取的是当前生效值
    （含用户自定义覆盖），所以速查表不会和实际行为漂移。
    """

    customize_requested = pyqtSignal()

    def __init__(self, groups, parent=None, theme: dict = None):
        super().__init__(parent)
        self._theme = _theme_palette(theme)
        self.setWindowTitle(t("shortcuts.cheatsheet_title"))
        self.resize(560, 680)
        self._setup_ui(list(groups))
        self._apply_style()

    def _setup_ui(self, groups):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(t("shortcuts.cheatsheet_search"))
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._apply_filter)
        layout.addWidget(self.search_input)

        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.tree.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tree.setUniformRowHeights(True)
        group_font = QFont()
        group_font.setBold(True)
        for title, _rows in groups:
            group_item = QTreeWidgetItem([title, ""])
            group_item.setFont(0, group_font)
            group_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.tree.addTopLevelItem(group_item)
        self.update_shortcuts(groups)
        self.tree.expandAll()
        self.tree.setColumnWidth(0, 360)
        layout.addWidget(self.tree, 1)

        btn_row = QHBoxLayout()
        self.customize_btn = QPushButton(t("shortcuts.cheatsheet_customize"))
        self.customize_btn.setObjectName("scReset")
        self.customize_btn.clicked.connect(self.customize_requested.emit)
        btn_row.addWidget(self.customize_btn)
        btn_row.addStretch(1)
        self.close_btn = QPushButton(t("shortcuts.cheatsheet_close"))
        self.close_btn.setObjectName("scSave")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

    def apply_language(self, groups):
        self.setWindowTitle(t("shortcuts.cheatsheet_title"))
        self.search_input.setPlaceholderText(t("shortcuts.cheatsheet_search"))
        self.customize_btn.setText(t("shortcuts.cheatsheet_customize"))
        self.close_btn.setText(t("shortcuts.cheatsheet_close"))
        self.update_shortcuts(groups)

    def update_shortcuts(self, groups):
        for index, (title, rows) in enumerate(groups):
            group = self.tree.topLevelItem(index)
            group.setText(0, title)
            group.takeChildren()
            for keys, description in rows:
                item = QTreeWidgetItem(group, [description, keys])
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._apply_filter(self.search_input.text())

    def _apply_filter(self, text: str):
        """空格分词、大小写不敏感的过滤：描述或键位包含全部词条才显示；
        组内全部被滤掉时连组标题一起隐藏。"""
        tokens = [tok for tok in text.lower().split() if tok]
        for gi in range(self.tree.topLevelItemCount()):
            group_item = self.tree.topLevelItem(gi)
            visible_children = 0
            for ci in range(group_item.childCount()):
                child = group_item.child(ci)
                haystack = (child.text(0) + " " + child.text(1)).lower()
                match = all(tok in haystack for tok in tokens)
                child.setHidden(not match)
                if match:
                    visible_children += 1
            group_item.setHidden(visible_children == 0)

    def _apply_style(self):
        c = self._theme
        self.setStyleSheet(f"""
            QDialog {{ background-color: {c['bg_dark']}; color: {c['text']}; }}
            QLineEdit {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                padding: 6px 10px;
                color: {c['text']};
            }}
            QLineEdit:focus {{ border-color: {c['accent']}; }}
            QTreeWidget {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                color: {c['text']};
                outline: none;
            }}
            QTreeWidget::item {{ padding: 4px 6px; }}
            QTreeWidget::item:selected {{ background-color: {c['accent']}; color: #ffffff; }}
            QPushButton {{
                background-color: {c['bg_medium']};
                border: 1px solid {c['border']};
                border-radius: 4px;
                padding: 6px 12px;
                color: {c['text']};
            }}
            QPushButton:hover {{ border-color: {c['accent']}; }}
            QPushButton#scSave {{ background-color: {c['accent']}; color: white; border: none; }}
            QPushButton#scSave:hover {{ background-color: {c['accent_hover']}; }}
            QPushButton#scReset {{ background-color: {c['bg_lighter']}; border: none; }}
            QPushButton#scReset:hover {{ background-color: {c['bg_hover']}; }}
        """)
