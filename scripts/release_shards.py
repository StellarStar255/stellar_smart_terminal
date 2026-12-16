"""Optional pytest plugin for the release matrix. Keep module fixtures together."""
from pathlib import Path
import sys

import pytest

SHARDS = 4
# Approximate seconds for the slower modules in v1.36.1. Unknown modules
# still run. Runners on each OS share weights, never a per-runner cache.
SECONDS = {
    "test_navigator_terminal_focus.py": 200,
    "test_navigator_output.py": 106,
    "test_ssh_client_recovery.py": 89,
    "test_git_async_ops.py": 67,
    "test_workspace_preferences.py": 64,
    "test_directory_new_window.py": 52,
    "test_gui_font_performance.py": 48,
    "test_preset_sync_windows.py": 44,
    "test_markdown_reading.py": 25,
    "test_git_workspace_repositories.py": 24,
    "test_tab_close_leaks_2026_09_tabs.py": 21,
    "test_tab_layout.py": 18,
    "test_local_quick_shell.py": 15,
    "test_paste_progress.py": 14,
    "test_window_navigator.py": 12,
    "test_sigint_wakeup.py": 11,
    "test_manual_recording.py": 10,
    "test_terminal_tui_selection_pty.py": 9,
    "test_terminal_async_paste.py": 7,
    "test_spring_reconcile.py": 7,
    "test_remote_reconnect_login.py": 6,
    "test_content_fonts.py": 6,
    "test_remote_forward_badge.py": 6,
    "test_live_search.py": 6,
    "test_theme_all_windows.py": 6,
    "test_menubar.py": 5,
    "test_theme_menubar_palette_all_windows.py": 5,
    "test_lazy_panels.py": 5,
}


# Windows spends more time on Explorer refresh and skips the POSIX SSH cases.
if sys.platform == "win32":
    SECONDS.update({
        "test_navigator_terminal_focus.py": 185,
        "test_git_async_ops.py": 85,
        "test_workspace_preferences.py": 67,
        "test_explorer_refresh.py": 60,
        "test_navigator_output.py": 59,
        "test_gui_font_performance.py": 49,
        "test_directory_new_window.py": 44,
        "test_git_workspace_repositories.py": 35,
        "test_preset_sync_windows.py": 24,
        "test_markdown_reading.py": 20,
        "test_local_quick_shell.py": 12,
        "test_ssh_client_recovery.py": 1,
    })


def assignments(paths):
    """Greedy longest-first scheduling with deterministic ties."""
    loads = [0] * SHARDS
    result = {}
    for path in sorted(set(paths), key=lambda p: (-SECONDS.get(p.name, 1), p)):
        index = loads.index(min(loads))
        result[path] = index + 1
        loads[index] += SECONDS.get(path.name, 1)
    return result


def pytest_addoption(parser):
    parser.addoption("--release-shard", type=int, choices=range(1, SHARDS + 1))


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    shard = config.getoption("--release-shard")
    if shard is None:
        return
    # Use repository paths, not the subset collected by a particular host.
    # Platform skips or optional imports must not shift the other modules.
    paths = set((config.rootpath / "tests").rglob("*.py"))
    groups = assignments(paths)
    selected, excluded = [], []
    for item in items:
        path = Path(item.path)
        if path not in groups:
            raise pytest.UsageError(f"Unassigned release test: {path}")
        (selected if groups[path] == shard else excluded).append(item)
    config.hook.pytest_deselected(items=excluded)
    items[:] = selected
