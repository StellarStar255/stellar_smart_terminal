"""主题配色表（从 main_window.py 拆出的纯数据）。

每个主题一套配色键（背景/前景/强调色/终端色板等）。MainWindow 以
`THEMES = themes.THEMES` 作为类属性引用本表，`self.THEMES[...]` 访问不变。
应用主题的逻辑（_apply_theme 等）仍在 main_window，因为它耦合大量 widget。
"""

THEMES = {
    "深蓝": {
        "name": "深蓝",
        "bg_darkest": "#0f0f1a",
        "bg_dark": "#1a1a2e",
        "bg_medium": "#16213e",
        "bg_light": "#2d2d44",
        "bg_lighter": "#3d3d5c",
        "bg_hover": "#4d4d6c",
        "accent": "#667eea",
        "accent_hover": "#7a8efa",
        "accent_pressed": "#5a6fd6",
        "text": "#eaeaea",
        "text_dim": "#888888",
        "border": "#3d3d5c",
        "success": "#4ade80",
        "success_hover": "#22c55e",
        "danger": "#ef4444",
        "danger_hover": "#dc2626",
        "terminal_bg": "#282c34",
        "terminal_fg": "#abb2bf",
    },
    "暗夜紫": {
        "name": "暗夜紫",
        "bg_darkest": "#13111a",
        "bg_dark": "#1e1a2e",
        "bg_medium": "#2a2440",
        "bg_light": "#3a3350",
        "bg_lighter": "#4a4360",
        "bg_hover": "#5a5370",
        "accent": "#a855f7",
        "accent_hover": "#c084fc",
        "accent_pressed": "#9333ea",
        "text": "#f0e6ff",
        "text_dim": "#9988aa",
        "border": "#4a4360",
        "success": "#4ade80",
        "success_hover": "#22c55e",
        "danger": "#f43f5e",
        "danger_hover": "#e11d48",
        "terminal_bg": "#1a1625",
        "terminal_fg": "#e0d6f0",
    },
    "琥珀": {
        "name": "琥珀",
        # 暖色主题：底是带一点暖褐调子的近黑（同午夜黑的思路，底接近中性才压得住
        # 工具栏的彩色品牌按钮），强调色是琥珀色，Start/Commit 保持绿色与之区分。
        # 这个位置以前是"森林绿"，绿色三版都不合用户眼，2026-09-20 换成暖色。
        "bg_darkest": "#0f0d0b",
        "bg_dark": "#171310",
        "bg_medium": "#1f1a16",
        "bg_light": "#2a231d",
        "bg_lighter": "#362d25",
        "bg_hover": "#443a30",
        "accent": "#f59e0b",
        "accent_hover": "#fbbf24",
        "accent_pressed": "#d97706",
        "text": "#f2ece4",
        "text_dim": "#a09384",
        "border": "#362d25",
        "success": "#22c55e",
        "success_hover": "#4ade80",
        "danger": "#ef4444",
        "danger_hover": "#f87171",
        "terminal_bg": "#121009",
        "terminal_fg": "#e8e0d4",
    },
    "午夜黑": {
        "name": "午夜黑",
        "bg_darkest": "#000000",
        "bg_dark": "#0a0a0a",
        "bg_medium": "#141414",
        "bg_light": "#1e1e1e",
        "bg_lighter": "#2a2a2a",
        "bg_hover": "#3a3a3a",
        "accent": "#3b82f6",
        "accent_hover": "#60a5fa",
        "accent_pressed": "#2563eb",
        "text": "#f5f5f5",
        "text_dim": "#888888",
        "border": "#2a2a2a",
        "success": "#22c55e",
        "success_hover": "#4ade80",
        "danger": "#ef4444",
        "danger_hover": "#f87171",
        "terminal_bg": "#000000",
        "terminal_fg": "#e0e0e0",
    },
    "石墨灰": {
        "name": "石墨灰",
        "bg_darkest": "#121314",
        "bg_dark": "#191a1b",
        "bg_medium": "#191a1b",
        "bg_light": "#202122",
        "bg_lighter": "#242526",
        "bg_hover": "#2b2c2d",
        "accent": "#297aa0",
        "accent_hover": "#2b7da3",
        "accent_pressed": "#216483",
        "text": "#bfbfbf",
        "text_dim": "#8c8c8c",
        "border": "#2a2b2c",
        "success": "#36724e",
        "success_hover": "#407e58",
        "danger": "#a23d36",
        "danger_hover": "#b34840",
        "terminal_bg": "#121314",
        "terminal_fg": "#bbbebf",
        "editor_syntax": "graphite",
        "editor_gutter_bg": "#121314",
        "editor_gutter_fg": "#858889",
        "editor_current_line_bg": "#242526",
        "file_list_selection": "#38393a",
        "toolbar_action_bg": "#343a43",
        "toolbar_action_hover": "#454d59",
        "toolbar_action_text": "#eef2f7",
        "toolbar_label": "#adb4bd",
        "toolbar_path": "#85ccef",
        "toolbar_start": "#60dda6",
        "toolbar_start_hover": "#85ebbd",
        "toolbar_start_pressed": "#48c992",
        "toolbar_start_text": "#092c20",
        # Resting fill, hover fill, label, optional selected fill.
        "toolbar_colors": {
            "explorer": ("#244436", "#305a47", "#a1f1ce", "#206649"),
            "git": ("#483629", "#604634", "#ffcc9d", "#80451d"),
            "remote": ("#203f52", "#2a526a", "#a5e0ff", "#185b80"),
            "split": ("#38374e", "#494863", "#dedaff"),
            "close": ("#4f3037", "#673e47", "#ffc1c6"),
            "editor": ("#283e5b", "#355274", "#bddcff"),
            "assistant": ("#40365a", "#544673", "#e1d0ff"),
        },
    },
    "浅色": {
        "name": "浅色",
        # macOS 风格浅色：近白的层级面板 + 中性灰按钮 + 单一蓝色强调色。
        # 深色主题里 darkest→hover 是"由暗到亮"的层级；浅色反过来，
        # darkest 是最灰的窗口底、medium 是纯白的输入区/列表。
        "bg_darkest": "#ececef",      # 窗口底 / 标签条 / 日志区
        "bg_dark": "#f5f5f7",         # 工具栏 / 面板 / 标签页 pane / 消息框
        "bg_medium": "#ffffff",       # 输入框 / 列表 / 状态栏 / 面板标题栏
        "bg_light": "#e3e3e8",        # 按下态 / 标签 hover / 分隔
        "bg_lighter": "#e8e8ed",      # 中性按钮底
        "bg_hover": "#dcdce2",        # 中性按钮 hover
        "accent": "#007aff",          # macOS 系统蓝
        "accent_hover": "#2b8cff",
        "accent_pressed": "#0062cc",
        "text": "#1d1d1f",            # 主文字（Apple 标准深灰）
        "text_dim": "#6e6e73",        # 次要文字
        "border": "#d1d1d6",          # 发丝线边框
        "success": "#2ea043",         # 白字可读的绿
        "success_hover": "#3fb950",
        "danger": "#e0383e",
        "danger_hover": "#f0555b",
        "terminal_bg": "#ffffff",
        "terminal_fg": "#1d1d1f",
        "is_light_theme": True,  # 标记这是浅色主题
        # 浅色主题专用的 ANSI 终端颜色（深色文字）
        "terminal_colors": {
            "black": "#1d1d1f",
            "red": "#c41a16",
            "green": "#007400",
            "brown": "#a85400",
            "yellow": "#a85400",
            "blue": "#0451a5",
            "magenta": "#bc05bc",
            "cyan": "#0598bc",
            "white": "#6e6e73",
            "default": "#1d1d1f",
        },
        "terminal_bright_colors": {
            "black": "#4e4e52",
            "red": "#de3124",
            "green": "#00a800",
            "brown": "#cc6600",
            "yellow": "#cc6600",
            "blue": "#2f86d2",
            "magenta": "#d416d4",
            "cyan": "#00a8a8",
            "white": "#3e3e42",
        },
        "selection_color": (0, 122, 255, 55),  # 系统蓝选区
        "cursor_color": (29, 29, 31, 200),  # 深色光标
    },
    "粉红": {
        "name": "粉红",
        "bg_darkest": "#1a0a14",
        "bg_dark": "#2e1a28",
        "bg_medium": "#3e2838",
        "bg_light": "#4e3848",
        "bg_lighter": "#5e4858",
        "bg_hover": "#6e5868",
        "accent": "#ec4899",
        "accent_hover": "#f472b6",
        "accent_pressed": "#db2777",
        "text": "#fce7f3",
        "text_dim": "#aa8899",
        "border": "#5e4858",
        "success": "#4ade80",
        "success_hover": "#22c55e",
        "danger": "#ef4444",
        "danger_hover": "#dc2626",
        "terminal_bg": "#1f1018",
        "terminal_fg": "#f0d8e8",
    },
}


def neutral_buttons(theme: dict) -> bool:
    """品牌色按钮是否走中性底（浅色主题一律如此；带色相底色的深色主题可用
    neutral_buttons 键选择同样处理）。"""
    return is_light(theme) or bool(theme.get('neutral_buttons'))


def is_light(theme: dict) -> bool:
    """该主题是否为浅色主题（浅色下品牌色按钮/彩色文字要走中性化处理）。"""
    return bool(theme.get('is_light_theme'))


def waiting_input_color(theme: dict) -> str:
    """Shared by terminal tabs and all window navigator markers."""
    return '#0369a1' if is_light(theme) else '#38bdf8'


def _rel_luminance(r: float, g: float, b: float) -> float:
    """WCAG 相对亮度（分量为 0～1）。"""
    def ch(v):
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def readable_on_light(color_hex: str, min_contrast: float = 4.5) -> str:
    """把窗口色这类"为深色背景挑的亮色"压暗到白底上可读（对比度 ≥ 4.5:1）。

    窗口色（#667eea/#22c55e/#facc15…）是按深色底选的高亮度色，直接当浅色
    主题里的文字色对比度只有 2～3:1（导航列表里的绿字/黄字几乎看不见）。
    这里只逐级压 HSL 亮度、不动色相，窗口之间仍靠颜色区分；黄色这类本身
    亮度就高的色相会被压得更狠。非法输入原样返回。
    """
    import colorsys
    s = str(color_hex or '').strip()
    if len(s) != 7 or not s.startswith('#'):
        return color_hex
    try:
        r, g, b = (int(s[i:i + 2], 16) / 255.0 for i in (1, 3, 5))
    except ValueError:
        return color_hex
    if (1.05 / (_rel_luminance(r, g, b) + 0.05)) >= min_contrast:
        return s.lower()
    h, l, sat = colorsys.rgb_to_hls(r, g, b)
    while l > 0.02:
        l -= 0.02
        r, g, b = colorsys.hls_to_rgb(h, l, sat)
        if (1.05 / (_rel_luminance(r, g, b) + 0.05)) >= min_contrast:
            break
    return '#%02x%02x%02x' % (round(r * 255), round(g * 255), round(b * 255))
