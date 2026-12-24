"""
FlowLayout - 自动换行的流式布局
根据容器宽度自动将子控件排列为多行
"""
from PyQt6.QtWidgets import QApplication, QLayout, QStyle
from PyQt6.QtCore import QRect, QSize, QPoint


class FlowLayout(QLayout):
    """自动换行布局：子控件按从左到右排列，超出宽度时自动换行"""

    def __init__(self, parent=None, h_spacing=5, v_spacing=5, shrinkable_widget=None, companion_widget=None):
        super().__init__(parent)
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self._shrinkable_widget = shrinkable_widget
        self._companion_widget = companion_widget
        self._items = []

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            minimum = item.minimumSize()
            if self._shrinkable_widget is not None and item.widget() is self._shrinkable_widget:
                # Keep room for a full search field when it wraps to its own row.
                minimum.setWidth(max(minimum.width(), item.sizeHint().width()))
            size = size.expandedTo(minimum)
        m = self.contentsMargins()
        size += QSize(m.left() + m.right(), m.top() + m.bottom())
        return size

    def _effective_item_size(self, item):
        """获取布局项的有效尺寸，匹配 QToolBar 的行为：
        使用 sizeHint 与 minimumSizeHint 的较大值，
        确保自定义样式控件（如带 stylesheet 的 QCheckBox）获得正确尺寸；
        但不超过控件的 maximumSize（如 setFixedSize 的按钮），否则
        minimumSizeHint 大于固定宽度时会在控件后预留多余空白。"""
        size = item.sizeHint()
        widget = item.widget()
        if widget:
            size = size.expandedTo(widget.minimumSizeHint())
            size = size.boundedTo(widget.maximumSize())
        return size

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        effective = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())

        # 第一遍：将 items 按行分组，计算每行高度
        rows = []  # [(row_height, [(item, item_size, x_pos), ...])]
        x = effective.x()
        row_height = 0
        current_row = []

        for item in self._items:
            widget = item.widget()
            # Include controls in a row being measured before its first show.
            if widget and widget.isHidden():
                continue

            item_size = self._effective_item_size(item)
            # 所有项（含分隔符）都使用相同的 h_spacing。
            # 间距只加在每项之后，若分隔符特殊处理为 0，则它前面有 5px、后面 0px，
            # 会导致分隔线左右不对称（偏右）；统一用 h_spacing 才能左右对称。
            spacing = self._h_spacing
            remaining = effective.right() + 1 - x
            shrinkable = widget is not None and widget is self._shrinkable_widget
            minimum_width = item.minimumSize().width() if shrinkable else item_size.width()
            if current_row and remaining < minimum_width:
                rows.append((row_height, current_row))
                current_row = []
                x = effective.x()
                remaining = effective.width()
                row_height = 0

            if shrinkable:
                # A transient button on the same row shares the preferred
                # search width. Keep the full field when it wraps independently.
                preferred = item_size.width()
                if self._companion_widget is not None:
                    for other, size, _ in current_row:
                        if other.widget() is self._companion_widget:
                            preferred -= size.width() + spacing
                            break
                item_size.setWidth(max(minimum_width, min(preferred, remaining)))
            current_row.append((item, item_size, x))
            x += item_size.width() + spacing
            row_height = max(row_height, item_size.height())

        if current_row:
            rows.append((row_height, current_row))

        # 计算所有行的总高度
        content_height = 0
        if rows:
            for row_h, _ in rows:
                content_height += row_h
            content_height += self._v_spacing * (len(rows) - 1)

        # 第二遍：整体垂直居中后，逐行放置 items（行内也垂直居中）
        available_h = effective.height()
        if available_h > content_height and content_height > 0 and not test_only:
            y = effective.y() + (available_h - content_height) // 2
        else:
            y = effective.y()

        for row_h, row_items in rows:
            if not test_only:
                for item, item_size, x_pos in row_items:
                    y_offset = (row_h - item_size.height()) // 2
                    logical = QRect(QPoint(x_pos, y + y_offset), item_size)
                    parent = self.parentWidget()
                    direction = parent.layoutDirection() if parent else QApplication.layoutDirection()
                    item.setGeometry(QStyle.visualRect(direction, effective, logical))
            y += row_h + self._v_spacing

        total_height = y - self._v_spacing - rect.y() + m.bottom() if rows else 0
        return total_height
