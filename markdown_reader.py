"""Focus reader, independent reading colors and typography controls."""
import os
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QActionGroup, QColor, QKeySequence, QPalette, QShortcut
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QMenu, QPushButton, QVBoxLayout
import app_config
from editor_highlighting import code_background, readable_color
from editor_status import ReaderToolbar
from i18n import t
from themes import THEMES


class MarkdownReaderMixin:
    _reader_palette = 'inherit_wrap'

    def _reader_theme(self):
        if self._focus_dialog and self._reader_palette == 'paper':
            return dict(THEMES['浅色'], terminal_bg='#f6f1e4', terminal_fg='#393329',
                        text='#342e24', text_dim='#685f4d', accent='#316956', border='#d7ccb8')
        if self._focus_dialog and self._reader_palette == 'soft_dark':
            return dict(THEMES['深蓝'], terminal_bg='#24272c', terminal_fg='#dadbd6',
                        text='#e9e7df', text_dim='#b1b6bd', accent='#86bcb5', border='#464d55')
        return self.theme

    def _set_reader_palette(self, value):
        location = self._md_location()
        self._reader_palette = value
        app_config.update_config({'markdown_reader_palette': value})
        self._apply_reader_palette()
        self._render_md_preview()
        self._restore_md_location(location)

    def _numbers_action(self, menu):
        action = menu.addAction(t('editor.code_numbers'))
        action.setCheckable(True)
        action.setChecked(self._md_browser.code_numbers)
        action.toggled.connect(self._show_numbers)

    def _show_numbers(self, enabled):
        self._md_browser.code_numbers = enabled
        app_config.update_config({'markdown_code_numbers': enabled})
        location = self._md_location()
        self._render_md_preview()
        self._restore_md_location(location)

    def _apply_reader_palette(self):
        theme = self._reader_theme()
        editor_bg = theme.get('terminal_bg', '#282c34')
        editor_fg = theme.get('terminal_fg', '#abb2bf')
        text = theme.get('text', '#eaeaea')
        text_dim = theme.get('text_dim', '#888888')
        border = theme.get('border', '#3d3d5c')
        accent = theme.get('accent', '#667eea')
        button_fg = readable_color(text_dim, code_background(theme)).name()
        if self._focus_dialog:
            self._focus_dialog.setStyleSheet(f"""
                QDialog, QFrame#readerControls {{ background: {editor_bg}; }}
                QPushButton {{ color: {editor_fg}; background: {editor_bg}; padding: 6px;
                               border: none; border-radius: 4px; }}
                QPushButton:hover {{ background: {border}; color: {readable_color(text, border).name()}; }}
            """)
        self._md_code_highlighter.apply_theme(theme)
        self._md_browser.track.setStyleSheet(f'background: {readable_color(accent, editor_bg, 3).name()};')
        scroll = ''
        if self._focus_dialog and self._reader_palette != 'inherit_wrap':
            scroll = f"""
                QScrollBar {{ background: {editor_bg}; border: none; }}
                QScrollBar:vertical {{ width: 10px; }}
                QScrollBar:horizontal {{ height: 10px; }}
                QScrollBar::handle {{ background: {readable_color(border, editor_bg, 3).name()};
                                      border-radius: 4px; min-height: 18px; min-width: 18px; }}
                QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
                QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
            """
        self._md_browser.setStyleSheet(scroll + f"""
            QTextBrowser {{
                background-color: {editor_bg};
                color: {editor_fg};
                border: none;
                padding: 14px 22px;
                font-size: {self._editor_point_size + 1}pt;
                selection-background-color: {accent};
                selection-color: {readable_color('white', accent).name()};
            }}
            QPushButton {{
                color: {button_fg};
                background: transparent; border: none; padding: 0 6px;
                font-size: {min(12, max(9, self._editor_point_size - 1))}pt;
            }}
            QPushButton:hover {{ background: {border}; color: {readable_color(text, border).name()}; }}
        """)
        self._md_browser.rule_color = QColor(border)
        md_palette = self._md_browser.palette()
        md_palette.setColor(QPalette.ColorRole.Link, QColor(accent))
        self._md_browser.setPalette(md_palette)

    def _style_menu(self, parent):
        menu = QMenu(parent)
        group = QActionGroup(menu)
        for name in ('inherit_wrap', 'paper', 'soft_dark'):
            action = menu.addAction(t('editor.' + name))
            group.addAction(action)
            action.setCheckable(True)
            action.setChecked(self._reader_palette == name)
            action.triggered.connect(lambda _, value=name: self._set_reader_palette(value))
        menu.addSeparator()
        self._numbers_action(menu)
        hide = menu.addAction(t('editor.auto_toolbar'))
        hide.setCheckable(True)
        hide.setChecked(getattr(self, '_auto_hide_reader', False))
        hide.toggled.connect(self._set_reader_auto)
        menu.addSeparator()
        for key, options in self._style_choices.items():
            submenu = menu.addMenu(t('editor.read_' + key))
            group = QActionGroup(submenu)
            for value in options:
                action = submenu.addAction(str(value) + (' px' if key == 'width' else '%'))
                group.addAction(action)
                action.setCheckable(True)
                action.setChecked(self._reading_style[key] == value)
                action.triggered.connect(lambda checked, k=key, v=value: self._set_reading_style(k, v))
        return menu

    def _set_reader_auto(self, enabled):
        self._auto_hide_reader = enabled
        self._reader_toolbar.set_auto(enabled)
        app_config.update_config({'markdown_reader_auto_hide': enabled})

    def _set_reading_style(self, key, value):
        self._reading_style[key] = value
        app_config.update_config({'markdown_reading_style': dict(self._reading_style)})
        location = self._md_location()
        self._md_browser.setMaximumWidth(self._reading_style['width'])
        self._render_md_preview()
        self._restore_md_location(location)

    def _focus_reading(self):
        """Temporarily host the same preview and search in a centred reader."""
        if self._focus_dialog or not self._md_preview_supported:
            return
        self._previous_mode = 'preview' if self._in_md_preview else 'source'
        if self._md_split:
            self._previous_mode = 'split'
        self._previous_scroll = self.editor.verticalScrollBar().value()
        if not self._in_md_preview or self._md_split:
            self._set_md_preview(True)
        dialog = self._focus_dialog = QDialog(self)
        dialog.setWindowTitle(os.path.basename(self._current_file) + ' · ' + t('editor.focus'))
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self._apply_reader_palette()
        layout = QVBoxLayout(dialog)
        toolbar = QHBoxLayout()
        self._reader_toolbar = ReaderToolbar(dialog, self._md_browser.viewport())
        self._reader_toolbar.setObjectName('readerControls')
        toolbar.setContentsMargins(0, 0, 0, 0)
        self._focus_nav = self._make_nav_buttons(toolbar)
        self._sync_nav_buttons()
        for label, action in ((t('editor.outline'), self._show_outline),
                              (t('editor.search_placeholder'), self._open_search),
                              (t('common.close') + '  Esc', dialog.reject)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            toolbar.addWidget(button)
        style_button = QPushButton('Aa')
        style_button.setToolTip(t('editor.typography'))
        style_button.setMenu(self._style_menu(style_button))
        toolbar.insertWidget(4, style_button)
        toolbar.insertStretch(5)
        self._reader_toolbar.setLayout(toolbar)
        layout.addWidget(self._reader_toolbar)
        self._reader_toolbar.set_auto(getattr(self, '_auto_hide_reader', False))
        searching = not self.search_bar.isHidden()
        layout.addWidget(self.search_bar)
        self.search_bar.setVisible(searching)
        row = QHBoxLayout()
        show_tree = not self.outline.isHidden()
        row.addWidget(self.outline)
        self.outline.setVisible(show_tree)
        row.addStretch(1)
        self._md_browser.setMaximumWidth(self._reading_style['width'])
        row.addWidget(self._md_browser, 100)
        row.addStretch(1)
        layout.addLayout(row, 1)
        self._md_browser.show()
        for key, slot in ((QKeySequence.StandardKey.Find, self._open_search),
                          (QKeySequence.StandardKey.FindNext, self._find_next_or_open),
                          (QKeySequence.StandardKey.FindPrevious, self._find_prev_or_open)):
            sc = QShortcut(QKeySequence(key), dialog)
            sc.activated.connect(slot)
        dialog.finished.connect(self._restore_reading)
        dialog.showMaximized()
        if self._reader_palette != 'inherit_wrap' or self._reading_style['lines'] != 158 or self._reading_style['spacing'] != 60:
            self._render_md_preview()
        self._md_browser.setFocus()

    def _restore_reading(self):
        dialog = self._focus_dialog
        self._reader_toolbar.set_auto(False)
        self._focus_dialog = None
        self._apply_reader_palette()
        if not self.search_bar.isHidden():
            self.search_bar.close_search()
        self.layout().insertWidget(self.layout().count() - 1, self.search_bar)
        self.search_bar.hide()
        shown = not self.outline.isHidden()
        self._reading_row.insertWidget(0, self.outline)
        self.outline.setVisible(shown)
        self._md_browser.setMaximumWidth(16777215)
        self._preview_layout.addWidget(self._md_browser)
        self._md_browser.show()
        dialog.deleteLater()
        if self._previous_mode != 'source' and (self._reader_palette != 'inherit_wrap' or self._reading_style['lines'] != 158 or self._reading_style['spacing'] != 60):
            self._render_md_preview()
        if self._previous_mode == 'split':
            self._set_live_preview(True)
            self._md_adjust.stop()
        elif self._previous_mode == 'source':
            self._set_md_preview(False, sync_scroll=False)
        if self._previous_mode != 'preview':
            self.editor.verticalScrollBar().setValue(self._previous_scroll)
        else:
            self._md_browser.setFocus()

