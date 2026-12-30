"""MainWindow 的主题/配色混入（从 main_window.py 拆出）。

纯方法搬迁，行为不变；_apply_theme 里对类级 _global_window_navigator
的引用经 host_class(self)。（大量 Qt 控件名只出现在 QSS 选择器字符串里、
并非 Python 符号，故不 import。）
"""
import re
from PyQt6 import sip
from PyQt6.QtCore import QPoint, QTimer, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QHBoxLayout, QMenu, QPushButton, QSplitter, QVBoxLayout,
    QWidget, QWidgetAction,
)
from i18n import t
from themes import is_light, neutral_buttons, readable_on_light

# 弹出菜单 / 消息框的 QSS 由主题推导并按用到的颜色值缓存：以前每次 popup 都
# 重建一段写死深色的字符串，主题遍历也触不到它们。
_QSS_CACHE: dict = {}


def _theme_key(theme: dict, *names) -> tuple:
    return tuple(str(theme.get(n, '')) for n in names)


def menu_qss(theme: dict, padding: str = "4px", radius: str = "6px") -> str:
    """临时 QMenu（设置菜单、排序子菜单、★ 快捷方式、颜色选择器）的统一样式。"""
    key = ("menu", padding, radius) + _theme_key(
        theme, 'bg_light', 'bg_medium', 'text', 'border', 'accent', 'text_dim')
    qss = _QSS_CACHE.get(key)
    if qss is None:
        # 浅色主题：菜单用纯白（bg_medium），灰底菜单在浅色下显得脏
        bg = theme.get('bg_medium' if is_light(theme) else 'bg_light', '#2d2d44')
        qss = f"""
            QMenu {{
                background-color: {bg};
                color: {theme.get('text', '#eaeaea')};
                border: 1px solid {theme.get('border', '#3d3d5c')};
                border-radius: {radius};
                padding: {padding};
            }}
            QMenu::item {{
                padding: 6px 24px 6px 12px;
                border-radius: 4px;
            }}
            QMenu::item:selected {{
                background-color: {theme.get('accent', '#667eea')};
                color: #ffffff;
            }}
            QMenu::item:disabled {{
                color: {theme.get('text_dim', '#666')};
            }}
            QMenu::separator {{
                height: 1px;
                background-color: {theme.get('border', '#3d3d5c')};
                margin: 4px 10px;
            }}
        """
        _QSS_CACHE[key] = qss
    return qss


def message_box_qss(theme: dict, check_image: str = "") -> str:
    """QMessageBox 样式：底色/文字/按钮全部取自主题，浅色主题是浅盒子、深色
    主题是深盒子。

    追加到 MainWindow 的样式表里之后，窗口下所有 QMessageBox（包括
    QMessageBox.warning() 这类静态调用弹出的）都按 Qt 层叠继承到，不必逐处
    设样式。设计要点：标题加粗，正文常规字重，默认按钮走
    accent 主色、其它按钮为次要样式，按钮圆角与工具栏一致。

    按钮**不能写 min-width**（哪怕写 0）：样式表里一出现 min-width，Qt 就把按钮的
    minimumWidth 改成"规则值 + 内边距"，布局从此只认这个显式最小值、不再看按文字
    算出的 minimumSizeHint；而 macOS 上 QMessageBox 恰好按布局最小宽度 setFixedSize，
    四个按钮全被压成同一个宽度，"Open Releases Page"/"Download & Install" 两头被
    截掉。想让短按钮不至于太窄，用左右 padding 撑，不用 min-width。
    """
    key = ("msgbox", check_image) + _theme_key(
        theme, 'bg_dark', 'bg_medium', 'bg_lighter', 'bg_hover', 'bg_light',
        'text', 'text_dim', 'border', 'accent', 'accent_hover')
    qss = _QSS_CACHE.get(key)
    if qss is None:
        accent = theme.get('accent', '#667eea')
        qss = f"""
            QMessageBox {{
                background-color: {theme.get('bg_dark', '#f0f0f0')};
            }}
            QMessageBox QLabel {{
                color: {theme.get('text', '#333333')};
                background-color: transparent;
                border: none;
                font-size: 13px;
            }}
            QMessageBox QLabel#qt_msgbox_label {{
                font-size: 16px;
                font-weight: bold;
                padding: 2px 4px 4px 0px;
            }}
            QMessageBox QLabel#qt_msgbox_informativelabel {{
                color: {theme.get('text', '#333333')};
                font-weight: normal;
                padding: 0px 4px 6px 0px;
            }}
            QMessageBox QTextBrowser, QMessageBox QPlainTextEdit {{
                background-color: {theme.get('bg_medium', '#ffffff')};
                color: {theme.get('text', '#333333')};
                border: 1px solid {theme.get('border', '#b6b6bd')};
                border-radius: 6px;
                padding: 4px;
            }}
            QMessageBox QFrame#pathPreview {{
                background-color: {theme.get('bg_medium', '#ffffff')};
                border: 1px solid {theme.get('border', '#b6b6bd')};
                border-radius: 7px;
            }}
            QMessageBox QFrame#pathPreview QTextEdit {{
                color: {theme.get('text', '#333333')};
                background: transparent;
                border: none;
                padding: 0;
                font-size: 12px;
            }}
            QMessageBox QFrame#pathPreview QToolButton {{
                color: {theme.get('text', '#333333')};
                background: transparent;
                border: none;
                border-radius: 4px;
                font-size: 12px;
                padding: 3px 6px;
            }}
            QMessageBox QFrame#pathPreview QToolButton:hover, QMessageBox QFrame#pathPreview QToolButton:focus {{
                background: {theme.get('bg_hover', '#ddd')};
            }}
            QMessageBox QCheckBox {{
                color: {theme.get('text', '#333333')};
                spacing: 6px;
            }}
            QMessageBox QCheckBox::indicator {{
                width: 16px; height: 16px;
                border: 1px solid {theme.get('border', '#b6b6bd')}; border-radius: 4px;
                background-color: {theme.get('bg_medium', '#ffffff')};
            }}
            QMessageBox QCheckBox::indicator:hover {{
                border-color: {accent};
            }}
            QMessageBox QCheckBox::indicator:checked {{
                border-color: {accent};
                background-color: {accent};
                {check_image}
            }}
            QMessageBox QPushButton {{
                background-color: {theme.get('bg_lighter', '#e0e0e0')};
                color: {theme.get('text', '#333333')};
                border: 1px solid {theme.get('border', '#999999')};
                padding: 6px 20px;
                border-radius: 6px;
                font-size: 13px;
            }}
            QMessageBox QPushButton:hover {{
                background-color: {theme.get('bg_hover', '#d0d0d0')};
                border-color: {accent};
            }}
            QMessageBox QPushButton:pressed {{
                background-color: {theme.get('bg_light', '#c0c0c0')};
            }}
            QMessageBox QPushButton:default {{
                background-color: {accent};
                border-color: {accent};
                color: #ffffff;
            }}
            QMessageBox QPushButton[danger="true"] {{
                background-color: #b52d38;
                border-color: #b52d38;
                color: white;
            }}
            QMessageBox QPushButton[danger="true"]:hover {{
                background-color: #96232e;
            }}
            QMessageBox QPushButton:default:hover {{
                background-color: {theme.get('accent_hover', accent)};
                border-color: {theme.get('accent_hover', accent)};
            }}
            /* Keep the button size constant as keyboard focus moves. */
            QMessageBox QPushButton:focus, QMessageBox QPushButton:focus:hover {{
                border: 2px solid {theme.get('text', '#333333')};
                padding: 5px 19px;
            }}
        """
        _QSS_CACHE[key] = qss
    return qss


def brand_button_qss(theme: dict, bg: str, hover: str, checked: str = None,
                     *, padding: str = "8px 15px", radius: str = "4px",
                     extra: str = "", text_color: str = "white") -> str:
    """品牌色/功能色按钮（Explorer 绿、Git 橙、Split 紫…）的主题化样式。

    深色主题保留原有的彩色底（深底上一排彩块是有层次的）；浅色主题走
    macOS 风格：全部中性灰底 + 深色文字，只有 checked（面板已打开）才上
    强调色 —— 浅色底上一排饱和彩块看起来像出了 bug，也没有"高级感"。
    """
    if neutral_buttons(theme):
        qss = f"""
            QPushButton {{
                background-color: {theme['bg_lighter']};
                color: {theme['text']};
                border: none;
                border-radius: {radius};
                padding: {padding};
                {extra}
            }}
            QPushButton:hover {{
                background-color: {theme['bg_hover']};
            }}
            QPushButton:pressed {{
                background-color: {theme['bg_light']};
            }}
        """
        if checked:
            qss += f"""
            QPushButton:checked {{
                background-color: {theme['accent']};
                color: #ffffff;
            }}
            QPushButton:checked:hover {{
                background-color: {theme['accent_hover']};
            }}
            """
        return qss
    qss = f"""
        QPushButton {{
            background-color: {bg};
            color: {text_color};
            border: none;
            border-radius: {radius};
            padding: {padding};
            {extra}
        }}
        QPushButton:hover {{
            background-color: {hover};
        }}
    """
    if checked:
        qss += f"""
        QPushButton:checked {{
            background-color: {checked};
        }}
        QPushButton:checked:hover {{
            background-color: {QColor(checked).lighter(118).name()};
        }}
        """
    return qss


def pane_splitter_qss(theme: dict) -> str:
    """分屏 QSplitter 手柄：以前构造时写死深色（#3d3d5c），浅色主题下每个
    分屏之间横着一道深线。"""
    return f"""
        QSplitter::handle {{
            background-color: {theme.get('border', '#3d3d5c')};
        }}
        QSplitter::handle:hover {{
            background-color: {theme.get('accent', '#667eea')};
        }}
    """


# 进程级共享类属性（全局导航器）经 window_host.host_class(self) 落到真正的
# MainWindow 上，不 import main_window。
from window_host import host_class
from app_logging import get_logger

logger = get_logger(__name__)


class ThemeMixin:

    def _init_theme_state(self):
        """ThemeMixin 的实例状态（唯一默认值）"""
        self._color_picker_expanded = False  # 窗口颜色选择菜单是否展开更多颜色

    def _on_icon_tint_changed(self, state):
        """图标蒙版开关变更 — 同主题一样是全局配置，联动到所有窗口"""
        self._use_icon_tint = (state == Qt.CheckState.Checked.value)
        cls = host_class(self)
        app = QApplication.instance()
        for widget in (app.topLevelWidgets() if app else []):
            if widget is self or not isinstance(widget, cls):
                continue
            widget._use_icon_tint = self._use_icon_tint
            cb = getattr(widget, 'icon_tint_checkbox', None)
            if cb is not None:
                cb.blockSignals(True)
                cb.setChecked(self._use_icon_tint)
                cb.blockSignals(False)
            widget._update_app_icon_by_theme()
        self._update_app_icon_by_theme()
        self._save_config()

    def _update_app_icon_by_theme(self):
        """根据当前主题和蒙版设置更新图标"""
        path = getattr(self, '_icon_path', None)
        if path is None or not path.exists():
            return
        theme = self.THEMES.get(self.current_theme, self.THEMES["午夜黑"])
        accent = theme['accent'] if self._use_icon_tint else None
        key = (path, accent)
        app = QApplication.instance()
        cached = getattr(app, '_stellar_theme_icon', None)
        if cached is None or cached[0] != key:
            icon = self._create_themed_icon(accent) if accent else QIcon(str(path))
            if icon.isNull():
                return
            app._stellar_theme_icon = key, icon
            app.setWindowIcon(icon)
        else:
            icon = cached[1]
        if self.windowIcon().cacheKey() != icon.cacheKey():
            self.setWindowIcon(icon)

    @staticmethod
    def _message_box_qss(theme: dict) -> str:
        """消息框样式（追加进主窗口样式表，窗口下所有 QMessageBox 按层叠继承）。"""
        from utils import checkbox_checkmark_url
        check_url = checkbox_checkmark_url()
        check_image = f"image: url({check_url});" if check_url else ""
        return message_box_qss(theme, check_image)

    @staticmethod
    def _sync_app_palette(t: dict):
        """应用级 QPalette / colorScheme 跟随主题。

        documentMode 标签栏空白区、菜单栏等"原生绘制"区域用的是 QPalette 而
        非 QSS（app.py 启动时设的是硬编码深色调色板，浅色主题下这些区域会
        留下一条深色，且给 QTabBar 设 QSS 会禁用 autoFillBackground，局部
        填充救不回来）。多窗口共享同一主题，改应用级调色板是安全的。
        """
        _pal = QPalette()
        _pal.setColor(QPalette.ColorRole.Window, QColor(t['bg_dark']))
        _pal.setColor(QPalette.ColorRole.WindowText, QColor(t['text']))
        _pal.setColor(QPalette.ColorRole.Base, QColor(t['bg_medium']))
        _pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t['bg_dark']))
        _pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(t['bg_light']))
        _pal.setColor(QPalette.ColorRole.ToolTipText, QColor(t['text']))
        _pal.setColor(QPalette.ColorRole.Text, QColor(t['text']))
        _pal.setColor(QPalette.ColorRole.Button, QColor(t['bg_light']))
        _pal.setColor(QPalette.ColorRole.ButtonText, QColor(t['text']))
        _pal.setColor(QPalette.ColorRole.Link, QColor(t['accent']))
        _pal.setColor(QPalette.ColorRole.Highlight, QColor(t['accent']))
        _pal.setColor(QPalette.ColorRole.HighlightedText, QColor('#ffffff'))
        _app = QApplication.instance()
        if _app is None:
            return
        _app.setPalette(_pal)
        # 强制原生外观（NSAppearance）跟随主题（Qt 6.8+）：conda 版 Qt 在
        # macOS 深色系统外观下会按原生外观画 documentMode 标签栏空白区等
        # 区域，连 QPalette 都绕过；colorScheme 是唯一对所有构建都生效的开关
        try:
            _app.styleHints().setColorScheme(
                Qt.ColorScheme.Light if t.get('is_light_theme')
                else Qt.ColorScheme.Dark)
        except AttributeError:
            pass  # Qt < 6.8 没有 setColorScheme，保持系统外观

    def _apply_theme(self, theme_name: str, *, shared=True):
        """应用主题到整个界面"""
        if theme_name not in self.THEMES:
            return

        t = self.THEMES[theme_name]
        light = is_light(t)
        neutral = neutral_buttons(t)  # 品牌色按钮走中性底（目前只有浅色主题）
        # 浅色主题用发丝线（1px）边框，2px 深灰框在浅色底上过重
        bw = "1px" if light else "2px"

        # 必须先于下面所有 setStyleSheet：被样式表接管的控件（WA_StyleSheet，
        # 如菜单栏）不吃应用级调色板的传播，只在重新 polish 时按"此刻"的
        # 应用调色板取色。若先重设样式表、后换调色板，逐窗口联动时先处理的
        # 窗口就会永远停在旧主题色上（Ubuntu 双窗口菜单栏颜色不一致）。
        if shared:
            self._sync_app_palette(t)

        # 主题会重写大量控件样式表。先把上次缩放过的控件还原成"未缩放基准"再清缓存：
        # _scale_gui_font_sizes 缓存未命中时会把控件当前样式当基准，若此时还停在已缩放
        # 的字号上，就会逐次放大（如 Switch 12→14→16）。先还原再清，保证下面重新缩放
        # 始终从未缩放基准算起。
        self._original_widget_styles.pop(id(self), None)  # Replaced below in a single subtree polish.
        self._restore_original_styles()
        self._original_widget_styles.clear()

        # 主窗口样式
        window_style = f"""
            QMainWindow {{
                background-color: {t['bg_darkest']};
            }}
            QToolBar {{
                background-color: {t['bg_dark']};
                border: none;
                spacing: 5px;
                padding: 4px 8px;
            }}
            QToolBar::separator {{
                background-color: {t['border']};
                width: 1px;
                margin-left: 0px;
                margin-right: 0px;
                margin-top: 6px;
                margin-bottom: 6px;
            }}
            QToolBar QPushButton {{
                background-color: {t['bg_lighter']};
                color: {t['text']};
                border: none;
                padding: 8px 15px;
                border-radius: 4px;
                font-size: 13px;
            }}
            QToolBar QPushButton:hover {{
                background-color: {t['bg_hover']};
            }}
            QToolBar QPushButton#startBtn, QToolBar QPushButton#startOptions {{
                background-color: {t.get('toolbar_start', t['success'])};
                color: {t.get('toolbar_start_text', t['text'])};
            }}
            QToolBar QPushButton#startBtn {{
                border-top-right-radius: 0px;
                border-bottom-right-radius: 0px;
                padding-left: 20px;
                padding-right: 4px;
            }}
            QToolBar QPushButton#startOptions {{
                border-top-left-radius: 0px;
                border-bottom-left-radius: 0px;
                padding-left: 0px;
                padding-right: 0px;
            }}
            QToolBar QPushButton#startOptions::menu-indicator {{
                image: none;
                width: 0;
            }}
            QToolBar QPushButton#startBtn:hover, QToolBar QPushButton#startOptions:hover,
            QToolBar QPushButton#startOptions:pressed {{
                background-color: {t.get('toolbar_start_hover', t['success_hover'])};
            }}
            QToolBar QPushButton#backgroundTerminals[expiring="true"] {{
                background-color: #ffab47;
                color: #301900;
            }}
            QToolBar QPushButton#backgroundTerminals[expiring="true"]:hover {{
                background-color: #ffbf70;
            }}
            QToolBar QPushButton#stopBtn {{
                background-color: {t['danger']};
            }}
            QToolBar QPushButton#stopBtn:hover {{
                background-color: {t['danger_hover']};
            }}
            QToolBar QPushButton#stopBtn:disabled {{
                background-color: {t['bg_lighter']};
                color: {t['text_dim']};
            }}
            QToolBar QPushButton#logToggleBtn {{
                background-color: {t['bg_lighter'] if neutral else t['accent']};
            }}
            QToolBar QPushButton#logToggleBtn:hover {{
                background-color: {t['bg_hover'] if neutral else t['accent_hover']};
            }}
            QToolBar QPushButton#logToggleBtn:checked {{
                background-color: {t['accent']};
                color: #ffffff;
            }}
            QToolBar QPushButton#logToggleBtn:checked:hover {{
                background-color: {t['accent_hover']};
            }}
            QToolBar QLabel {{
                color: {t.get('toolbar_label', t['text_dim'])};
            }}
            QStatusBar QPushButton#sessionStatus, QStatusBar QPushButton#phoneShareStatus {{
                color: {t['text']};
                background: transparent;
                border: none;
                border-radius: 4px;
                padding: 2px 8px;
            }}
            QStatusBar QPushButton#sessionStatus:hover, QStatusBar QPushButton#phoneShareStatus:hover {{
                background-color: {t['bg_hover']};
            }}
            QStatusBar {{
                background-color: {t['bg_medium']};
                color: {t['text']};
                border-top: 1px solid {t['bg_light']};
            }}
            QLineEdit {{
                background-color: {t.get('input_bg', t['bg_medium'])};
                border: {bw} solid {t['border']};
                border-radius: 4px;
                padding: 6px;
                color: {t['text']};
                font-size: 14px;
            }}
            QLineEdit:focus {{
                border-color: {t['accent']};
            }}
            QComboBox {{
                background-color: {t.get('input_bg', t['bg_medium'])};
                border: 1px solid {t['border']};
                border-radius: 4px;
                padding: 4px 8px;
                color: {t['text']};
            }}
            QComboBox:hover {{
                border-color: {t['accent']};
            }}
            QComboBox QAbstractItemView {{
                background-color: {t['bg_medium']};
                color: {t['text']};
                selection-background-color: {t['accent']};
                border: 1px solid {t['border']};
            }}
            /* 一旦给 ::item 写了 padding/圆角，Qt 就不再画 selection-background-color，
               但 selection-color（白）照用 —— 浅色主题下选中项白字白底完全消失 */
            QComboBox QAbstractItemView::item:selected {{
                background-color: {t['accent']};
                color: #ffffff;
            }}
            QCheckBox {{
                color: {t['text']};
            }}
            QCheckBox::indicator {{
                width: 16px;
                height: 16px;
                border: {bw} solid {t['border']};
                border-radius: 3px;
                background-color: {t['bg_medium']};
            }}
            QCheckBox::indicator:checked {{
                border: {bw} solid {t['accent']};
                background-color: {t['accent']};
            }}
        """ + self._message_box_qss(t)
        if 'toolbar_start' in t:
            window_style += f"""
                QToolBar QPushButton#startBtn {{
                    font-weight: 600;
                }}
                QToolBar QPushButton#startBtn:enabled:pressed {{
                    background-color: {t['toolbar_start_pressed']};
                }}
                QToolBar QPushButton#startBtn:disabled {{
                    background-color: {t['bg_lighter']};
                    color: {t['text_dim']};
                }}
                QToolBar QPushButton#stopBtn:enabled, QToolBar QPushButton#logToggleBtn:enabled {{
                    color: #ffffff;
                }}
            """
        if 'toolbar_action_bg' in t:
            window_style += f"""
                QToolBar QPushButton[toolbarGroup="actions"]:enabled {{
                    background-color: {t['toolbar_action_bg']};
                    color: {t['toolbar_action_text']};
                }}
                QToolBar QPushButton[toolbarGroup="actions"]:enabled:hover {{
                    background-color: {t['toolbar_action_hover']};
                }}
            """
        if self._gui_font_size:
            self._original_widget_styles[id(self)] = (self, window_style)
        self.setStyleSheet(self._scaled_gui_style(window_style, self._gui_font_size, window=True))

        self.start_options.menu().setStyleSheet(
            menu_qss(t, padding="5px") + "QMenu { font-size: 14px; }"
        )

        # 主分割器样式
        self.sidebar_splitter.setStyleSheet(f"""
            QSplitter::handle {{
                background-color: {t['border']};
            }}
            QSplitter::handle:hover {{
                background-color: {t['accent']};
            }}
        """)

        # 标签页样式：选中态与下方 pane 同色融合，靠顶部高亮条 + 加粗白字区分
        self.tab_widget.setStyleSheet(f"""
            QTabWidget::pane {{
                border: none;
                background-color: {t['bg_dark']};
            }}
            QTabWidget::tab-bar {{
                alignment: left;
            }}
            QTabBar {{
                background-color: {t['bg_darkest']};
                border: none;
            }}
            QTabBar::tab {{
                background-color: {t['bg_medium']};
                color: {t['text_dim']};
                padding: 6px 4px 6px 18px;
                margin-right: 2px;
                margin-top: 4px;
                border-top-left-radius: 7px;
                border-top-right-radius: 7px;
                border-top: 2px solid transparent;
            }}
            QTabBar::tab:selected {{
                background-color: {t['bg_dark']};
                color: {t['text']};
                margin-top: 0px;
                padding-top: 10px;
                border-top: 2px solid {t['accent']};
            }}
            QTabBar::tab:hover:!selected {{
                background-color: {t['bg_light']};
                color: {t['text']};
            }}
        """)
        # 信息栏样式
        self.info_frame.setStyleSheet(f"""
            QFrame {{
                background-color: {t['bg_medium']};
                border-top: 1px solid {t['bg_light']};
            }}
            QLabel {{
                color: {t['text_dim']};
                font-size: 12px;
            }}
        """)

        # 工作目录工具栏样式
        self.dir_toolbar.setStyleSheet(f"""
            QToolBar {{
                background-color: {t['bg_medium']};
                border: none;
                padding: 4px 8px;
                spacing: 5px;
            }}
            QToolBar::separator {{
                background-color: {t['border']};
                width: 1px;
                margin-left: 0px;
                margin-right: 0px;
                margin-top: 5px;
                margin-bottom: 5px;
            }}
        """)

        # 固定流式工具栏样式
        if self._pinned_flow_toolbar:
            self._pinned_flow_toolbar.setStyleSheet(f"""
                QToolBar {{
                    padding: 0px;
                    margin: 0px;
                    spacing: 0px;
                    background-color: {t['bg_dark']};
                    border: none;
                }}
            """)
            self._pinned_flow_widget.setStyleSheet(f"""
                QWidget#pinnedFlowWidget {{
                    background-color: {t['bg_dark']};
                }}
            """)
            # 更新分隔符颜色（_FlowSeparator 自绘，需调用 set_line_color）
            if self._flow_layout:
                for i in range(self._flow_layout.count()):
                    item = self._flow_layout.itemAt(i)
                    w = item.widget() if item else None
                    if w is not None and w.objectName() == "_flow_separator":
                        w.set_line_color(t['border'])

        # 自绘控件的颜色不吃 QSS，要显式下发：下拉三角、导航分隔条抓手
        try:
            from widgets import CenteredComboBox
            for combo in self.findChildren(CenteredComboBox):
                combo.set_arrow_color(t['text'])
        except Exception:
            logger.debug("_apply_theme: combo arrow colour failed", exc_info=True)
        handle = getattr(self, 'nav_resize_handle', None)
        if handle is not None and hasattr(handle, 'set_colors'):
            handle.set_colors(t['border'], t['accent'])

        # 工作目录标签样式
        self.dir_label.setStyleSheet(f"color: {t.get('toolbar_label', t['text_dim'])}; font-size: 12px;")

        # 工作目录下拉框样式
        self.working_dir_combo.setStyleSheet(f"""
            QComboBox {{
                background-color: {t.get('input_bg', t['bg_dark'])};
                border: 1px solid {t['border']};
                border-radius: 4px;
                padding: 4px 8px;
                padding-right: 25px;
                color: {t['text']};
                font-size: 12px;
            }}
            QComboBox:focus {{
                border-color: {t['accent']};
            }}
            QComboBox::drop-down {{
                border: none;
                width: 25px;
                subcontrol-origin: padding;
                subcontrol-position: right center;
            }}
            QComboBox QAbstractItemView {{
                background-color: {t['bg_dark']};
                color: {t['text']};
                selection-background-color: {t['accent']};
                border: 1px solid {t['border']};
            }}
            QComboBox QLineEdit {{
                background-color: {t.get('input_bg', t['bg_dark'])};
                color: {t['text']};
                border: none;
                padding: 0;
            }}
        """)

        # 目录操作使用同一套尺寸；避免返回按钮继承主工具栏的大号 padding。
        directory_button_metrics = "font-size: 12px; min-height: 20px;"
        directory_secondary_qss = f"""
            QPushButton {{
                background-color: {t['bg_lighter']};
                color: {t['text']};
                padding: 4px 12px;
                {directory_button_metrics}
                border: none;
                border-radius: 4px;
            }}
            QPushButton:hover {{
                background-color: {t['bg_hover']};
            }}
            QPushButton:pressed {{
                background-color: {t['bg_light']};
            }}
            QPushButton:disabled {{
                color: {t['text_dim']};
                background-color: {t['bg_lighter']};
            }}
        """
        for button in (self.dir_back_btn, self.browse_btn):
            button.setStyleSheet(directory_secondary_qss)

        self.open_dir_window_btn.setStyleSheet(brand_button_qss(
            t, t['accent'], t['accent_hover'],
            padding="4px 12px", radius="4px", extra=directory_button_metrics))

        # 历史目录按钮样式（浅色主题走中性按钮）
        self.dir_dropdown_btn.setStyleSheet(brand_button_qss(
            t, t['accent'], t['accent_hover'],
            padding="4px 2px", radius="4px", extra=directory_button_metrics))

        # 预设切换按钮样式 - 浅色主题使用浅灰色
        if t.get('is_light_theme'):
            self.preset_switch_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['bg_lighter']};
                    color: {t['text']};
                    border: none;
                    border-radius: 6px;
                    font-size: 12px;
                    padding: 4px 8px;
                }}
                QPushButton:hover {{
                    background-color: {t['bg_hover']};
                }}
                QPushButton:pressed {{
                    background-color: {t['bg_light']};
                }}
            """)
        else:
            self.preset_switch_btn.setStyleSheet(f"""
                QPushButton {{
                    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                        stop:0 {t['accent']}, stop:1 {t['accent_pressed']});
                    color: white;
                    border: none;
                    border-radius: 6px;
                    font-size: 12px;
                    padding: 4px 8px;
                }}
                QPushButton:hover {{
                    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                        stop:0 {t['accent_hover']}, stop:1 {t['accent']});
                }}
                QPushButton:pressed {{
                    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                        stop:0 {t['accent_pressed']}, stop:1 {t['accent']});
                }}
            """)

        # 右上角按钮容器背景
        self.new_tab_container.setStyleSheet(f"background-color: {t['bg_dark']};")

        # 快速启动按钮样式 - 浅色主题使用浅灰色
        if t.get('is_light_theme'):
            self.quick_launch_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['bg_lighter']};
                    color: {t['text']};
                    border: none;
                    border-radius: 4px;
                    font-size: 14px;
                    font-family: 'Segoe UI Emoji', 'Apple Color Emoji', 'Noto Color Emoji', Arial, sans-serif;
                    font-weight: bold;
                    padding: 0;
                    margin: 0;
                }}
                QPushButton:hover {{
                    background-color: {t['bg_hover']};
                }}
            """)
            self.new_tab_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['bg_lighter']};
                    color: {t['text']};
                    border: none;
                    border-radius: 4px;
                    font-size: 16px;
                    font-family: 'Segoe UI Emoji', 'Apple Color Emoji', 'Noto Color Emoji', Arial, sans-serif;
                    font-weight: bold;
                    padding: 0;
                    margin: 0;
                }}
                QPushButton:hover {{
                    background-color: {t['bg_hover']};
                }}
            """)
        else:
            self.quick_launch_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['accent']};
                    color: #ffffff;
                    border: none;
                    border-radius: 4px;
                    font-size: 14px;
                    font-family: 'Segoe UI Emoji', 'Apple Color Emoji', 'Noto Color Emoji', Arial, sans-serif;
                    font-weight: bold;
                    padding: 0;
                    margin: 0;
                }}
                QPushButton:hover {{
                    background-color: {t['accent_hover']};
                }}
            """)
            self.new_tab_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['success']};
                    color: #000000;
                    border: none;
                    border-radius: 4px;
                    font-size: 16px;
                    font-family: 'Segoe UI Emoji', 'Apple Color Emoji', 'Noto Color Emoji', Arial, sans-serif;
                    font-weight: bold;
                    padding: 0;
                    margin: 0;
                }}
                QPushButton:hover {{
                    background-color: {t['success_hover']};
                }}
            """)

        # 日志面板标题栏样式
        self.log_header.setStyleSheet(f"""
            QFrame {{
                background-color: {t['bg_medium']};
                border-bottom: 1px solid {t['border']};
            }}
        """)

        # 日志标题样式
        self.log_title.setStyleSheet(f"color: {t['accent']}; font-weight: bold;")

        # 清空日志按钮样式
        self.clear_log_btn.setStyleSheet(f"""
            QPushButton {{
                padding: 4px 10px;
                font-size: 11px;
                background-color: {t['bg_lighter']};
                color: {t['text']};
                border: none;
                border-radius: 4px;
            }}
            QPushButton:hover {{
                background-color: {t['bg_hover']};
            }}
        """)

        # 日志文本区域样式
        self.log_text.setStyleSheet(f"""
            QTextEdit {{
                background-color: {t['bg_darkest']};
                color: {t['text']};
                border: none;
            }}
        """)

        # Explorer 面板样式
        if hasattr(self, 'explorer_panel'):
            self.explorer_panel.apply_theme(t)

        # Remote Explorer 面板样式
        if hasattr(self, 'remote_panel'):
            self.remote_panel.apply_theme(t)

        # 内置文件编辑器样式
        if hasattr(self, 'editor_area'):
            self.editor_area.apply_theme(t)

        # Explorer 面板容器标题栏样式（直接使用保存的引用，避免 findChildren 搜索）
        if hasattr(self, '_explorer_header'):
            self._explorer_header.setStyleSheet(f"""
                QFrame {{
                    background-color: {t['bg_medium']};
                    border-bottom: 1px solid {t['border']};
                }}
            """)
        # 面板标题：品牌色按钮走中性底的主题（浅色）标题也用正文色
        if hasattr(self, '_explorer_title'):
            self._explorer_title.setStyleSheet(
                f"color: {t['text'] if neutral else '#22c55e'}; font-weight: bold;")

        # Explorer 切换按钮样式
        if hasattr(self, 'explorer_toggle_btn'):
            self.explorer_toggle_btn.setStyleSheet(
                brand_button_qss(t, '#22c55e', '#4ade80', '#16a34a'))

        # Git 面板样式
        if hasattr(self, 'git_panel'):
            self.git_panel.apply_theme(t)
        for view in self._git_detail_views():
            view.apply_theme(t)

        # Git 面板容器标题栏样式（直接使用保存的引用，避免 findChildren 搜索）
        if hasattr(self, '_git_header'):
            self._git_header.setStyleSheet(f"""
                QFrame {{
                    background-color: {t['bg_medium']};
                    border-bottom: 1px solid {t['border']};
                }}
            """)
        if hasattr(self, '_git_title'):
            self._git_title.setStyleSheet(
                f"color: {t['text'] if neutral else '#f97316'}; font-weight: bold;")

        # Git 切换按钮样式
        if hasattr(self, 'git_toggle_btn'):
            self.git_toggle_btn.setStyleSheet(
                brand_button_qss(t, '#f97316', '#fb923c', '#ea580c'))

        # VS Code 打开按钮样式
        if hasattr(self, 'vscode_open_btn'):
            self.vscode_open_btn.setStyleSheet(
                brand_button_qss(t, '#007ACC', '#1a8ad4'))

        # Cursor 打开按钮样式
        if hasattr(self, 'cursor_open_btn'):
            self.cursor_open_btn.setStyleSheet(
                brand_button_qss(t, '#7c3aed', '#8b5cf6'))

        # 手机和设置按钮随主题调整图标颜色。
        for attr, icon in (('phone_btn', 'phone'), ('toolbar_settings_btn', 'gear')):
            button = getattr(self, attr, None)
            if button is None:
                continue
            from git_widget import _make_git_tool_icon
            if attr == "phone_btn":
                from mobile_terminal import update_phone_button
                update_phone_button(button)
            else:
                button.setIcon(_make_git_tool_icon(icon, t['text'] if light else '#eaeaea', 16))
            button.setStyleSheet(f"""
                QPushButton {{
                    background-color: {t['bg_lighter']};
                    color: {t['text']};
                    border: none;
                    border-radius: 4px;
                    font-size: 16px;
                }}
                QPushButton:hover {{
                    background-color: {t['bg_hover']};
                }}
            """)

        # ===== 以下控件构造时写死了深色（默认主题），必须按主题重设，
        # 否则浅色主题下会残留一块块深色补丁 =====

        # 工具栏灰色小标签（Preset:/Theme:/Language:/GUI Font:/Opacity:）
        for _name in ('preset_label', 'theme_label', 'lang_label',
                      'gui_font_label', 'opacity_label'):
            _lbl = getattr(self, _name, None)
            if _lbl is not None:
                _lbl.setStyleSheet(f"color: {t.get('toolbar_label', t['text_dim'])};")

        # 预设下拉框（构造样式见 _setup_toolbar，这里仅替换颜色）
        if hasattr(self, 'preset_combo'):
            scrollbar = self.preset_combo.view().verticalScrollBar()
            scrollbar.setStyleSheet(f"""
                QScrollBar:vertical {{
                    width: 12px; background: {t['bg_darkest']}; margin: 0;
                    border-radius: 6px;
                }}
                QScrollBar::handle:vertical {{
                    background: {t['text_dim']}; min-height: 20px;
                    border-radius: 4px; margin: 1px 2px;
                }}
                QScrollBar::handle:vertical:hover {{ background: {t['text']}; }}
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
                QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
            """)
            self.preset_combo.setStyleSheet(f"""
                QComboBox {{
                    background-color: {t.get('input_bg', t['bg_medium'])};
                    border: {bw} solid {t['border']};
                    border-radius: 6px;
                    padding: 5px 12px;
                    padding-right: 36px;
                    color: {t['text']};
                    font-size: 12px;
                    combobox-popup: 0;
                }}
                QComboBox:focus {{
                    border-color: {t['accent']};
                }}
                QComboBox::drop-down {{
                    subcontrol-origin: padding;
                    subcontrol-position: center right;
                    width: 32px;
                    border: none;
                    background: transparent;
                }}
                QComboBox::down-arrow {{
                    image: none;
                    width: 18px;
                    height: 18px;
                    background: transparent;
                }}
                QComboBox QAbstractItemView {{
                    background-color: {t['bg_medium']};
                    color: {t['text']};
                    selection-background-color: {t['accent']};
                    selection-color: #ffffff;
                    border: 1px solid {t['border']};
                    border-radius: 4px;
                    outline: none;
                    padding: 4px;
                }}
                QComboBox QAbstractItemView::item {{
                    min-height: 28px;
                    padding: 0px 6px;
                    border-radius: 4px;
                }}
                QComboBox QAbstractItemView::item:selected {{
                    background-color: {t['accent']};
                    color: #ffffff;
                }}
                QComboBox QAbstractItemView::item:hover {{
                    background-color: {t['accent_hover']};
                    color: #ffffff;
                }}
            """)

        # 主题下拉框
        if hasattr(self, 'theme_combo'):
            self.theme_combo.setStyleSheet(f"""
                QComboBox {{
                    background-color: {t.get('input_bg', t['bg_medium'])};
                    border: 1px solid {t['border']};
                    border-radius: 4px;
                    padding: 4px 8px;
                    color: {t['text']};
                    min-width: 70px;
                    margin-right: 6px;
                    combobox-popup: 0;
                }}
                QComboBox:hover {{
                    border-color: {t['accent']};
                }}
                QComboBox::drop-down {{
                    border: none;
                    width: 20px;
                }}
                QComboBox QAbstractItemView {{
                    background-color: {t['bg_medium']};
                    color: {t['text']};
                    selection-background-color: {t['accent']};
                    selection-color: #ffffff;
                    border: 1px solid {t['border']};
                    border-radius: 4px;
                    outline: none;
                    padding: 4px;
                }}
                QComboBox QAbstractItemView::item {{
                    min-height: 28px;
                    padding: 0px 6px;
                    border-radius: 4px;
                }}
                QComboBox QAbstractItemView::item:selected {{
                    background-color: {t['accent']};
                    color: #ffffff;
                }}
                QComboBox QAbstractItemView::item:hover {{
                    background-color: {t['accent_hover']};
                    color: #ffffff;
                }}
            """)

        # 语言 / GUI 字号 / 透明度下拉框（构造时共用 _COMBO_STYLE）
        _combo_qss = f"""
            QComboBox {{
                background-color: {t.get('input_bg', t['bg_medium'])};
                border: 1px solid {t['border']};
                border-radius: 4px;
                padding: 4px 8px;
                color: {t['text']};
                combobox-popup: 0;
            }}
            QComboBox:hover {{
                border-color: {t['accent']};
            }}
            QComboBox::drop-down {{
                border: none;
                width: 20px;
            }}
            QComboBox QAbstractItemView {{
                background-color: {t['bg_medium']};
                color: {t['text']};
                selection-background-color: {t['accent']};
                selection-color: #ffffff;
                border: 1px solid {t['border']};
                border-radius: 4px;
                outline: none;
                padding: 4px;
            }}
            QComboBox QAbstractItemView::item {{
                min-height: 28px;
                padding: 0px 6px;
                border-radius: 4px;
            }}
            QComboBox QAbstractItemView::item:selected {{
                background-color: {t['accent']};
                color: #ffffff;
            }}
            QComboBox QAbstractItemView::item:hover {{
                background-color: {t['accent_hover']};
                color: #ffffff;
            }}
        """
        for _name in ('lang_combo', 'gui_font_spin', 'opacity_spin'):
            _combo = getattr(self, _name, None)
            if _combo is not None:
                _combo.setStyleSheet(_combo_qss)

        # 工具栏勾选框（Image @prefix / Image to CWD / Window Navigator / Tint）：
        # 指示器的 unchecked/checked 伪类必须整套重设，通用 QCheckBox 规则穿不透
        _checkbox_qss = f"""
            QCheckBox {{
                color: {t.get('toolbar_label', t['text_dim'])};
                font-size: 11px;
                spacing: 8px;
            }}
            QCheckBox::indicator {{
                width: 16px;
                height: 16px;
            }}
            QCheckBox::indicator:unchecked {{
                border: {bw} solid {t['border']};
                border-radius: 3px;
                background-color: {t['bg_medium']};
            }}
            QCheckBox::indicator:checked {{
                border: {bw} solid {t['accent']};
                border-radius: 3px;
                background-color: {t['accent']};
            }}
        """
        for _name in ('image_prefix_checkbox', 'image_local_checkbox',
                      'window_nav_checkbox', 'icon_tint_checkbox',
                      'sidebar_sync_checkbox'):
            _cb = getattr(self, _name, None)
            if _cb is not None:
                _cb.setStyleSheet(_checkbox_qss)

        # Remote 切换按钮（深色：品牌色 + 固定白字；浅色：中性按钮）
        if hasattr(self, 'remote_toggle_btn'):
            self.remote_toggle_btn.setStyleSheet(
                brand_button_qss(t, '#38bdf8', '#7dd3fc', '#0284c7'))

        # 分屏管理组（Split / V-Split / Close Split / Close Tab）：构造时写死的
        # 紫/蓝/棕/红底以前从不随主题重设，浅色主题下是四块深色补丁
        for _name, _bg, _hover in (
            ('split_btn', '#5a4d7a', '#6a5d8a'),
            ('split_v_btn', '#4d5a7a', '#5d6a8a'),
            ('close_split_btn', '#8b5a3a', '#9b6a4a'),
            ('close_tab_btn', '#8b3a3a', '#9b4a4a'),
        ):
            _btn = getattr(self, _name, None)
            if _btn is not None:
                style = brand_button_qss(t, _bg, _hover, text_color=t.get('toolbar_action_text', t['text']))
                _btn.setStyleSheet(style + f"QPushButton:disabled {{ background-color: {t['bg_lighter']}; color: {t['text_dim']}; }}")

        if self.tab_widget.count() == 0:
            self.status_indicator.setStyleSheet(f"color: {t['text_dim']}; font-size: 16px;")

        # LLM 配置按钮（紫底白帽子）：浅色主题中性底 + 强调色帽子
        _llm = getattr(self, 'llm_config_btn', None)
        if _llm is not None:
            from git_widget import _make_git_tool_icon
            _llm.setIcon(_make_git_tool_icon(
                'wizard_hat', t['accent'] if neutral_buttons(t) else 'white', 20))
            _llm.setStyleSheet(brand_button_qss(
                t, '#7c3aed', '#8b5cf6', padding="0px", radius="6px"))

        # 标签页 × 按钮与分屏手柄：构造时按当时主题生成，切主题后要整批重设
        from widgets import TabCloseButton
        _tab_bar = self.tab_widget.tabBar()
        for _i in range(_tab_bar.count()):
            _cb = _tab_bar.tabButton(_i, _tab_bar.ButtonPosition.RightSide)
            if isinstance(_cb, TabCloseButton):
                _cb.set_theme(t)
        _split_qss = pane_splitter_qss(t)
        for _sp in self.tab_widget.findChildren(QSplitter):
            _sp.setStyleSheet(_split_qss)

        # 窗口标题色/颜色圆点边框跟随主题（浅色主题把窗口色压暗到可读）
        if hasattr(self, 'title_label'):
            self._update_title_label_color()
        if hasattr(self, 'color_btn'):
            self._update_color_btn_style()

        # 命令搜索框（Cmd+K）
        if hasattr(self, 'command_palette'):
            self.command_palette.apply_theme(t)
        tour = getattr(self, '_onboarding_tour', None)
        if tour is not None:
            tour.apply_theme(t)

        # 窗口导航面板：内嵌面板 + 全局浮动面板
        if getattr(self, 'nav_panel', None) is not None:
            self.nav_panel.apply_theme(t)
        _global_nav = host_class(self)._global_window_navigator
        if shared and _global_nav is not None:
            try:
                if not sip.isdeleted(_global_nav):
                    _global_nav.apply_theme(t)
            except Exception:
                logger.debug("_apply_theme: suppressed exception", exc_info=True)

        # 更新所有终端的颜色
        for terminals in self.tab_terminals.values():
            for terminal in terminals:
                terminal.bg_color = QColor(t['terminal_bg'])
                terminal.fg_color = QColor(t['terminal_fg'])
                # 应用浅色主题专用颜色
                if t.get('is_light_theme'):
                    terminal.set_light_theme_colors(
                        t.get('terminal_colors'),
                        t.get('terminal_bright_colors'),
                        t.get('selection_color'),
                        t.get('cursor_color')
                    )
                else:
                    terminal.reset_to_dark_theme_colors()
                terminal._invalidate_render_cache()

        # 更新窗口和Dock图标（根据设置决定是否使用蒙版）
        self._update_app_icon_by_theme()

        # 主题切换后重新应用 GUI 字体缩放（样式表已被主题覆盖；缓存已在方法开头
        # 还原+清空，此时所有控件都处于未缩放基准，缩放不会复合放大）。
        if self._gui_font_size != 0:
            self._scale_gui_font_sizes(self._gui_font_size)
        if hasattr(self, 'command_palette'):
            self.command_palette.line_edit.setFixedHeight(self.preset_combo.sizeHint().height())

        # 样式变更后刷新 flow layout 高度
        if self._pinned_flow_toolbar is not None and self._pinned_flow_toolbar.isVisible():
            QTimer.singleShot(0, self._update_flow_toolbar_height)

    def _create_themed_icon(self, theme_color: str) -> QIcon:
        """创建带主题色蒙版的图标

        给原始图标叠加一层半透明主题色蒙版，使整个图标带有主题色调
        使用 QPainter CompositionMode 实现高效的颜色叠加
        """
        if not hasattr(self, '_icon_path') or not self._icon_path.exists():
            return QIcon()

        # 加载原始图标
        original_pixmap = QPixmap(str(self._icon_path))
        if original_pixmap.isNull():
            return QIcon()

        # 创建结果 pixmap
        result = QPixmap(original_pixmap.size())
        result.fill(Qt.GlobalColor.transparent)

        painter = QPainter(result)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 先绘制原始图标
        painter.drawPixmap(0, 0, original_pixmap)

        # 使用 SourceAtop 模式叠加半透明主题色（只影响非透明区域）
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
        theme_qcolor = QColor(theme_color)
        theme_qcolor.setAlpha(60)  # 约 23% 透明度，颜色比较淡
        painter.fillRect(result.rect(), theme_qcolor)

        painter.end()

        return QIcon(result)

    def _update_title_label_color(self):
        """更新标题标签颜色

        字号必须跟随当前 GUI 字体缩放：本方法在改窗口颜色时会被重复调用，
        若直接写死 13px 会把 _scale_gui_font_sizes 放大过的字号打回原形，
        导致「改过颜色的窗口」和「没改过的窗口」标题字号不一致。
        """
        color = self._themed_window_color()
        title_style = f"color: {color}; font-weight: bold;" if self.nav_panel.in_title_slot else ""
        self.nav_panel.window_menu_button.setStyleSheet(
            f"QToolButton#navigatorSwitcher {{ border-bottom: 3px solid {color}; {title_style} }}"
        )
        base_ss = f"color: {color}; font-size: 13px; font-weight: bold;"
        scale = self._current_gui_font_scale()
        scaled_ss = re.sub(
            r'font-size:\s*(\d+)px',
            lambda m: f'font-size: {max(7, round(int(m.group(1)) * scale))}px',
            base_ss,
        )
        self.title_label.setStyleSheet(scaled_ss)
        # 始终把"未缩放"的 base_ss 登记为缩放基准：_scale_gui_font_sizes 命中缓存时
        # 会用 base_ss（13px）而非当前已缩放的样式去算，避免 _apply_theme 清缓存后
        # 把已缩放值（15px）误当基准导致二次缩放（15→18px）。
        self._original_widget_styles[id(self.title_label)] = (self.title_label, base_ss)

    def _current_theme_dict(self) -> dict:
        return self.THEMES.get(getattr(self, 'current_theme', None), self.THEMES["午夜黑"])

    def _themed_window_color(self) -> str:
        """作为文字色使用的窗口色：浅色主题下压暗到可读，深色主题原样。"""
        color = self._window_color
        if is_light(self._current_theme_dict()):
            return readable_on_light(color)
        return color


    def _pane_splitter_qss(self) -> str:
        """当前主题下分屏手柄的样式（新建 splitter 时用）。"""
        return pane_splitter_qss(self._current_theme_dict())

    def _update_color_btn_style(self):
        """更新颜色按钮样式"""
        th = self._current_theme_dict()
        self.color_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: {self._window_color};
                border: 2px solid {th['border']};
                border-radius: 12px;
            }}
            QPushButton:hover {{
                border-color: {th['accent']};
            }}
        """)

    def _show_color_picker(self):
        """显示颜色选择器弹窗（支持展开更多颜色）"""
        menu = QMenu(self)
        menu.setStyleSheet(menu_qss(
            self.THEMES.get(self.current_theme, self.THEMES["午夜黑"]),
            padding="12px", radius="10px"))

        # 状态记录

        # 主容器
        main_widget = QWidget()
        main_layout = QVBoxLayout(main_widget)
        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(10)

        def create_color_btn(color):
            """创建单个颜色按钮"""
            btn = QPushButton()
            btn.setFixedSize(36, 36)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            border = "3px solid #ffffff" if color == self._window_color else "2px solid #555"
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {color};
                    border: {border};
                    border-radius: 18px;
                }}
                QPushButton:hover {{
                    border: 3px solid #ffffff;
                }}
            """)
            btn.clicked.connect(lambda checked, c=color: self._set_window_color(c, menu))
            return btn

        def create_color_row(colors):
            """创建一行颜色按钮"""
            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(10)
            for color in colors:
                row_layout.addWidget(create_color_btn(color))
            return row_widget

        # 第一行：常用颜色
        main_layout.addWidget(create_color_row(self.WINDOW_COLORS_PRIMARY))

        # 如果已展开，显示所有颜色
        if self._color_picker_expanded:
            main_layout.addWidget(create_color_row(self.WINDOW_COLORS_EXTENDED))
            main_layout.addWidget(create_color_row(self.WINDOW_COLORS_SPECIAL))

        # 展开/收起按钮
        expand_btn = QPushButton(t("color_picker.collapse") if self._color_picker_expanded else t("color_picker.expand"))
        expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        expand_btn.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: #aaa;
                border: none;
                font-size: 12px;
                padding: 4px 8px;
            }
            QPushButton:hover {
                color: #ffffff;
            }
        """)

        def toggle_expand():
            self._color_picker_expanded = not self._color_picker_expanded
            menu.close()
            # 重新打开菜单以显示新布局
            def show_picker():
                if not sip.isdeleted(self):
                    self._show_color_picker()
            QTimer.singleShot(50, show_picker)

        expand_btn.clicked.connect(toggle_expand)
        main_layout.addWidget(expand_btn, alignment=Qt.AlignmentFlag.AlignCenter)

        action = QWidgetAction(menu)
        action.setDefaultWidget(main_widget)
        menu.addAction(action)

        # 显示在按钮下方
        menu.exec(self.color_btn.mapToGlobal(QPoint(0, self.color_btn.height())))
