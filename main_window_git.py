"""MainWindow 的 Git 侧面板混入（从 main_window.py 拆出）。面板搭建、显示/隐藏、diff/output 查看、GUI 字体应用。纯方法搬迁，行为不变。"""
import time
from functools import cached_property

from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout
from git_repository_picker import GitRepositoryPicker
from git_widget import GitDiffView, GitOutputView, GitPanel
from transfer_progress import ElidedLabel


class GitPanelMixin:

    def _git_detail_views(self):
        # Refresh only existing pages without triggering their descriptors.
        for name in ('git_diff_view', 'git_output_view'):
            if name in vars(self):
                yield vars(self)[name]

    def _create_git_detail(self, view_type):
        view = view_type(theme=self.THEMES.get(self.current_theme, self.THEMES["午夜黑"]))
        view.closed.connect(self._hide_git_diff)
        self._main_content_stack.addWidget(view)
        if self._gui_font_size > 0:
            self._scale_gui_font_sizes(self._gui_font_size, root=view)
        return view

    @cached_property
    def git_diff_view(self):
        return self._create_git_detail(GitDiffView)

    @cached_property
    def git_output_view(self):
        return self._create_git_detail(GitOutputView)

    def _apply_gui_font_to_git_panel(self):
        """把当前 GUI 字号应用到 Git 面板：diff 查看器 + 提交 graph（默认12pt，6-32）。

        graph 是 QPainter 手绘文字，既不吃应用级 QSS 的 font-size，也不会跟随
        setFont——必须显式按当前 GUI 字号重设（这正是它之前不联动的原因）。
        在 _apply_global_zoom（改字号时）和 Git 面板创建后各调一次，保证即时联动
        且初始也正确。
        """
        if not (hasattr(self, 'git_panel') and self.git_panel is not None):
            return
        # 只认 GUI Font：显式字号钳制到 6-32；Auto 用默认 12（缩放偏移不参与）
        if self._gui_font_size > 0:
            target = max(6, min(32, self._gui_font_size))
        else:
            target = 12
        if hasattr(self.git_panel, 'diff_text'):
            font = self.git_panel.diff_text.font()
            if font.pointSize() != target:
                font.setPointSize(target)
                self.git_panel.diff_text.setFont(font)
        if getattr(self.git_panel, 'graph_widget', None) is not None:
            self.git_panel.graph_widget.set_font_size(target)

    def _setup_git_panel(self):
        """设置 Git 面板"""
        layout = QVBoxLayout(self.git_panel_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Git 面板标题栏（保存引用以便主题切换时直接访问）
        self._git_header = QFrame()
        self._git_header.setStyleSheet("""
            QFrame {
                background-color: #16213e;
                border-bottom: 1px solid #3d3d5c;
            }
        """)
        git_header_layout = QHBoxLayout(self._git_header)
        git_header_layout.setContentsMargins(10, 5, 10, 5)

        self._git_title = QLabel("Git")
        self._git_title.setStyleSheet("color: #f97316; font-weight: bold;")
        git_header_layout.addWidget(self._git_title)

        self._git_single_repo = ElidedLabel(elide_mode=Qt.TextElideMode.ElideLeft)
        git_header_layout.addWidget(self._git_single_repo, 1)
        self._git_picker = GitRepositoryPicker(defaults=self._git_repository_defaults)
        self._git_picker.repository_chosen.connect(self._remember_git_repository)
        self._git_picker.choices_changed.connect(self._update_git_repository_title)
        git_header_layout.addWidget(self._git_picker, 1)
        self._git_picker.repository_selected.connect(self._activate_git_repository)
        self._pending_git_panels = {}
        self._git_drafts = {}

        # 隐藏按钮
        hide_btn = QPushButton("×")
        hide_btn.setFixedSize(24, 24)
        hide_btn.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: #888;
                border: none;
                font-size: 16px;
            }
            QPushButton:hover {
                color: #eaeaea;
            }
        """)
        hide_btn.clicked.connect(self._toggle_git_panel)
        git_header_layout.addWidget(hide_btn)

        layout.addWidget(self._git_header)

        # GitPanel 本体推迟到首次打开再建（见 _ensure_git_panel）：它会建
        # GitManager、读配置、起 3 分钟 fetch 定时器，而默认是隐藏的。

    def _ensure_git_panel(self):
        """首次需要时才构造 GitPanel 并接线；之后直接返回已建实例。"""
        panel = getattr(self, 'git_panel', None)
        if panel is not None:
            return panel
        current_theme = self.THEMES.get(self.current_theme, self.THEMES["午夜黑"])
        panel = GitPanel(theme=current_theme)
        panel.diff_requested.connect(self._show_git_diff)
        panel.worktree_context_invalidated.connect(self._on_git_worktree_context_invalidated)
        panel.output_requested.connect(self._show_git_output)
        panel.workers_idle.connect(self._release_idle_git_panel)
        panel.background_notice.connect(self._show_background_git_notice)
        panel.repository_missing.connect(self._on_git_repository_missing)
        panel.header.refresh_clicked.connect(self._git_picker.rescan)
        panel.proxy_chosen.connect(self._set_window_proxy)
        panel.commit_height_changed.connect(self._on_git_commit_height_changed)
        panel.body_sizes_changed.connect(self._on_git_body_sizes_changed)
        self._attach_git_panel(panel)
        return panel

    def _attach_git_panel(self, panel):
        current_theme = self.THEMES.get(self.current_theme, self.THEMES["午夜黑"])
        # 懒建的面板错过了启动时那次 _apply_theme：所有只在 apply_theme 里
        # 完成的初始化（头部工具按钮的图标等）要在这里补一遍
        panel.apply_theme(current_theme)
        self.git_panel = panel
        panel.set_background(False)
        panel.apply_language()
        if self._window_proxy is not None:
            panel.git_manager.set_proxy(self._window_proxy)
        self.git_panel_container.layout().addWidget(panel)
        if self._gui_font_size > 0:
            self._scale_gui_font_sizes(self._gui_font_size, root=panel)
        # 面板默认按 12pt 初始化，但 GUI 字号可能已是别的值（启动时缩放已应用过）→
        # 创建后立刻按当前 GUI 字号重设 diff/graph，避免初始字号不联动。
        self._apply_gui_font_to_git_panel()

        # Restore the splitter sizes shared by the Git sidebar.
        if isinstance(self._saved_git_body_sizes, list) and self._saved_git_body_sizes:
            panel.apply_body_sizes(self._saved_git_body_sizes)
        elif isinstance(self._saved_git_commit_height, int) and self._saved_git_commit_height > 0:
            panel.apply_commit_height(self._saved_git_commit_height)

        panel.show()

    def _update_git_repository_title(self):
        count = self._git_picker.count()
        show_picker = count > 1 or (count == 1 and not self._git_picker.active_root)
        self._git_picker.setVisible(show_picker)
        self._git_single_repo.setVisible(not show_picker)
        self._git_single_repo.setText(self._git_picker.currentText() if count == 1 else '')
        self._git_single_repo.setToolTip(self._git_picker.active_root)

    def _remember_git_repository(self, directory, root):
        import app_config
        from i18n import t

        # A manually reopened folder has no window snapshot to restore.
        def remember(config):
            choices = config.get('git_repository_defaults')
            if not isinstance(choices, dict):
                choices = {}
            choices.pop(directory, None)
            choices[directory] = root
            config['git_repository_defaults'] = dict(list(choices.items())[-50:])

        if not app_config.update_config_with(remember, description='Git repository selection'):
            self.statusbar.showMessage(t('status.config_save_failed'), 5000)
        self._checkpoint_workspace()

    def _open_git_repository(self, path):
        if self.git_panel_visible:
            self._git_picker.set_workspace(self._window_cwd, selected=path)
        else:
            self._toggle_git_panel(selected=path)

    def _activate_git_repository(self, root):
        draft = None
        panel = getattr(self, 'git_panel', None)
        if panel is not None and (panel.git_manager._repo_path or '') != root:
            # Each in-flight operation keeps the panel and manager it started with.
            if 'git_diff_view' in vars(self):
                self.git_diff_view.set_context(None, None, False)
            if self._main_content_stack.currentWidget() in self._git_detail_views():
                self._hide_git_diff()
            self._pending_git_panels[panel.git_manager._repo_path] = panel
            panel.set_background(True)
            panel.hide()
            self.git_panel_container.layout().removeWidget(panel)
            self.git_panel = None
            self._retire_git_panel(panel)
            panel = None
        if panel is None:
            panel = self._pending_git_panels.pop(root, None)
            if panel is None:
                panel = self._ensure_git_panel()
                draft = self._git_drafts.pop(root, None)
            else:
                self._attach_git_panel(panel)
        panel.set_repository(root, exact=True, has_choices=bool(self._git_picker.count()))
        if draft:
            panel.restore_draft(*draft)

    def _on_git_repository_missing(self, root, message):
        if self.sender() is self.git_panel and root == self._git_picker.active_root:
            self._git_picker.set_workspace(self._git_picker.workspace, rescan=True)
            self._show_background_git_notice(root, message)

    def _show_background_git_notice(self, root, message):
        self.statusbar.showMessage(f"{root} — {message}", 10000)

    def _release_idle_git_panel(self):
        self._retire_git_panel(self.sender())

    def _retire_git_panel(self, panel):
        root = panel.git_manager._repo_path
        if self._pending_git_panels.get(root) is not panel or panel._active_workers:
            return
        del self._pending_git_panels[root]
        draft = panel.draft_state()
        if draft[0]:
            self._git_drafts[root] = draft
        else:
            self._git_drafts.pop(root, None)
        panel.shutdown()
        panel.deleteLater()

    def _shutdown_git_panels(self):
        self._git_picker.cancel_scan()
        deadline = time.monotonic() + GitPanel._SHUTDOWN_WAIT_MS / 1000
        for panel in [self.git_panel, *self._pending_git_panels.values()]:
            if panel is not None:
                panel.shutdown(deadline=deadline)
        self._pending_git_panels.clear()

    def _on_git_commit_height_changed(self, height: int):
        """记住用户拖拽出的 Git 提交区高度（关闭时随配置一起落盘）。"""
        if isinstance(height, int) and height > 0:
            self._saved_git_commit_height = height

    def _on_git_body_sizes_changed(self, sizes: list):
        """记住用户拖拽出的 Git body 各栏高度（关闭时随配置一起落盘）。"""
        if isinstance(sizes, list) and sizes and all(isinstance(s, int) and s >= 0 for s in sizes):
            self._saved_git_body_sizes = list(sizes)

    def _show_git_diff(self, title: str, diff_content: str,
                       file_path: str = "", staged: bool = False):
        """在主内容区（右侧大空间）显示左右并排 diff，暂时盖住终端。

        file_path/staged 来自 GitPanel.diff_requested，连同 GitManager 一起
        交给 GitDiffView，使其支持 hunk 级暂存/取消暂存；为空则纯展示。
        """
        if isinstance(self.sender(), GitPanel) and self.sender() is not self.git_panel:
            return
        if file_path and getattr(self, 'git_panel', None) is not None:
            self.git_diff_view.set_context(self.git_panel.git_manager, file_path, staged)
        else:
            self.git_diff_view.set_context(None, None, False)
        self.git_diff_view.set_diff(title, diff_content)
        self._main_content_stack.setCurrentWidget(self.git_diff_view)

    def _show_git_output(self, title: str, output: str, translation=None):
        """在主内容区显示 pull 的 git 输出（进度 / fast-forward / 文件统计）。"""
        if isinstance(self.sender(), GitPanel) and self.sender() is not self.git_panel:
            return
        self.git_output_view.set_output(title, output, translation)
        self._main_content_stack.setCurrentWidget(self.git_output_view)

    def _on_git_worktree_context_invalidated(self):
        if self.sender() is not self.git_panel or 'git_diff_view' not in vars(self):
            return
        self.git_diff_view.set_context(None, None, False)
        if self._main_content_stack.currentWidget() is self.git_diff_view:
            self._hide_git_diff()

    def _hide_git_diff(self):
        """关闭 diff / 输出视图，回到终端。"""
        if getattr(self, "git_panel", None) is not None:
            self.git_panel.cancel_detail_request()
        self._main_content_stack.setCurrentWidget(self.tab_widget)

    def _toggle_git_panel(self, *, selected=None, sync_visibility=True, defer_content=False):
        """切换 Git 面板显示"""
        self.git_panel_visible = not self.git_panel_visible
        self.git_toggle_btn.setChecked(self.git_panel_visible)

        if self.git_panel_visible:
            # 有打开的文件时不收起编辑器——切左侧面板不该牵连中间编辑区，
            # 大面积布局跳变会打断视觉注意力（与 Remote 面板的恢复逻辑对齐）：
            # - 编辑器已在 main_splitter（左右分屏）→ 原地不动
            # - 停在 explorer/remote_splitter（上下分屏，宿主面板即将隐藏）→
            #   迁到 main_splitter 继续以左右分屏显示，文件不消失
            # 必须在 hide 任何容器之前判断可见性：编辑器若内嵌在 explorer/
            # remote 面板里，容器一藏 isVisible() 就恒为 False 了。
            keep_editor = (hasattr(self, 'editor_area')
                           and self.editor_area.isVisible()
                           and self._editor_has_any_file())

            # 隐藏 Explorer 面板
            self.explorer_panel_visible = False
            self.explorer_toggle_btn.setChecked(False)
            self.explorer_panel_container.hide()

            if keep_editor:
                if self.main_splitter.indexOf(self.editor_area) < 0:
                    self._place_editor_in_main_splitter()
            else:
                # 没有打开的文件：照旧收回默认家并隐藏
                self._home_editor_hidden()

            self.git_panel_container.show()
            self.left_panel_container.show()
            # 设置仓库路径
            if not defer_content:
                self._git_picker.set_workspace(self._window_cwd, selected=selected, rescan=True)
            # 同时隐藏 Remote 面板
            if getattr(self, 'remote_panel_visible', False):
                self.remote_panel_visible = False
                if hasattr(self, 'remote_toggle_btn'):
                    self.remote_toggle_btn.setChecked(False)
                self.remote_panel_container.hide()
        else:
            self.git_panel_container.hide()
            # 关 Git 面板时若正显示 diff，回到终端，别把终端盖住
            self._hide_git_diff()
            # 如果其他面板也隐藏，则隐藏整个左侧容器
            if not self.explorer_panel_visible and not getattr(self, 'remote_panel_visible', False):
                self.left_panel_container.hide()

        self._sync_embedded_nav()
        self._update_splitter_sizes()
        self._reconcile_spring_after_layout_change()
        QTimer.singleShot(0, self._flush_terminal_resizes)
        self._sidebar_panel_toggled('git', sync_visibility)
