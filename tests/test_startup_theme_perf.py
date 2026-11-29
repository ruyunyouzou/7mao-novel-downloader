# -*- coding: utf-8 -*-
"""启动主题预解析优化的回归测试。

锁定三点，防止后续改动把启动慢/浅色残留问题改回来：
- _resolve_startup_dark 对 dark/light/system/dynamic 的解析与 set_theme_mode 一致；
- 构造期按最终主题初始化，浅色启动不残留深色（detailPane/title_bar/theme_status）；
- 构造期的精简内联同步（include_pages=False）不重复触发各页 apply_colors。

不触网，只构造一次 MainWindow（offscreen）。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeSelf:
    def _system_theme_is_dark(self):
        return True


def test_resolve_startup_dark_matches_theme_mode(qapp):
    from gui.main_window import MainWindow

    fake = _FakeSelf()
    assert MainWindow._resolve_startup_dark(fake, "light") is False
    assert MainWindow._resolve_startup_dark(fake, "dark") is True
    # dynamic 沿用深色（与 set_theme_mode 一致）
    assert MainWindow._resolve_startup_dark(fake, "dynamic") is True
    # system 跟随系统；未知值兜底深色
    assert MainWindow._resolve_startup_dark(fake, "system") is True
    assert MainWindow._resolve_startup_dark(fake, "whatever") is True


@pytest.fixture(scope="module")
def light_window(qapp):
    """以 light 模式构造一次主窗口，构造完成后恢复被 patch 的配置读取。"""
    import gui.main_window as mw
    from gui.resource_path import plugin_dir
    from gui.plugin import PluginManager

    orig_get = mw.DataStore.settings_get

    def patched_get(self, key, default=None):
        if key == "theme_mode":
            return "light"
        return orig_get(self, key, default)

    mw.DataStore.settings_get = patched_get
    try:
        pm = PluginManager(plugin_dir(), app=None)
        pm.load_all()
        win = mw.MainWindow(pm)
        yield win
    finally:
        mw.DataStore.settings_get = orig_get


def test_light_startup_has_no_dark_residue(light_window):
    w = light_window
    assert w._dark_theme is False
    # detailPane 边框应为浅色，而不是构造时写死的深色 #2c2c2c
    assert "#2c2c2c" not in w.detailPane.styleSheet()
    assert "#e5e5e5" in w.detailPane.styleSheet()
    # 标题栏应为浅色底 #ffffff，而不是深色 #1e1e1e
    assert "#ffffff" in w.title_bar.styleSheet()
    assert "#1e1e1e" not in w.title_bar.styleSheet()
    # theme_status 内联色应已按用户强调色同步：再同步一次不应变化
    before = w.theme_status.styleSheet()
    w._sync_inline_accent(include_pages=False)
    assert w.theme_status.styleSheet() == before, \
        "构造期应已同步强调色，浅色启动不应残留写死色"


def test_light_startup_cards_and_nav_are_light(light_window):
    """轻量主题动作链必须跑完整，避免浅色启动残留深色卡片/导航栏。"""
    from PySide6.QtWidgets import QAbstractButton, QFrame

    w = light_window
    # 导航栏按钮不应残留深色底 #1826c6da / #3a26c6da
    nav_btn = None
    for btn in w.tabs.findChildren(QAbstractButton):
        if btn.styleSheet() and "26c6da" in btn.styleSheet():
            nav_btn = btn
            break
    if nav_btn is not None:
        ss = nav_btn.styleSheet()
        assert "#1826c6da" not in ss and "#3a26c6da" not in ss, \
            "浅色启动导航栏按钮残留深色底"

    # 侧栏背景应为浅色 #fff，而不是深色 BG_TOP (#1e1e1e)
    side = w.tabs.side
    assert "#1e1e1e" not in side.styleSheet(), "浅色启动侧栏残留深色背景"


def test_startup_sync_skips_page_recolor(light_window):
    w = light_window
    calls = {"n": 0}

    names = ("stats_view", "help_view", "calibre_view",
             "weread_view", "notebook_view", "plugins_view")
    originals = []
    for name in names:
        view = getattr(w, name, None)
        if view is not None and hasattr(view, "apply_colors"):
            originals.append((view, view.apply_colors))

            def counted(_view=view, _orig=view.apply_colors):
                calls["n"] += 1
                return _orig()

            view.apply_colors = counted

    try:
        w._sync_inline_accent(include_pages=False)
        assert calls["n"] == 0, \
            f"构造期精简同步不应重复刷新各页 apply_colors，实际 {calls['n']} 次"
        w._sync_inline_accent(include_pages=True)
        assert calls["n"] > 0, "完整同步应刷新各页 apply_colors"
    finally:
        for view, orig in originals:
            view.apply_colors = orig
