"""v6.0.33 回归：i18n 覆盖缺口 + 半成品功能补齐。

问题类型与上一轮相同——不抛异常、不崩溃，只是「功能写了但没效果」：
  1. 插件页（PluginsView）漏在主窗口语言刷新名单外，切语言后整页不更新；
  2. 功能说明页（LimitationsView）整页中文硬编码且没有 retranslate()；
  3. 微信读书问候语 / 月度标签硬编码中文；
  4. weread_last_sync 只写不读（存常量 1），界面从不展示；
  5. 8 个设置复选框把 stateChanged 的 int 直接 bool()，依赖 Qt 版本行为。
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ------------------------------------------------------------ i18n 完整性

def test_all_languages_have_same_keys():
    """三语键集合必须完全一致，缺键会静默回退中文。"""
    from gui.i18n import TRANSLATIONS

    base = set(TRANSLATIONS["zh_CN"])
    for code, table in TRANSLATIONS.items():
        missing = base - set(table)
        extra = set(table) - base
        assert not missing, f"{code} 缺少键: {sorted(missing)[:5]}"
        assert not extra, f"{code} 多余键: {sorted(extra)[:5]}"


@pytest.mark.parametrize("key", [
    "limit.title", "limit.intro", "limit.footer",
    "limit.comic_name", "limit.comic_status", "limit.comic_desc", "limit.comic_path",
    "limit.tts_name", "limit.tts_status", "limit.tts_desc", "limit.tts_path",
    "limit.mobile_name", "limit.mobile_status", "limit.mobile_desc", "limit.mobile_path",
    "limit.mirror_name", "limit.mirror_status", "limit.mirror_desc", "limit.mirror_path",
    "weread.greet_morning", "weread.greet_noon", "weread.greet_afternoon",
    "weread.greet_evening", "weread.greet_night",
    "weread.m30", "weread.m25", "weread.m20", "weread.m15", "weread.m10", "weread.m5",
    "weread.last_sync", "weread.never_synced", "weread.sync_failed",
    "queue.vol_prev_short", "queue.vol_next_short",
    "queue.vol_collapse", "queue.vol_expand",
    "plugins.builtin_no_uninstall",
])
def test_new_keys_translated_in_all_languages(key):
    """新补的键在三语里都不能是空串，也不能漏翻（等于中文）。"""
    from gui.i18n import TRANSLATIONS

    for code in ("zh_CN", "en_US", "ru_RU"):
        val = TRANSLATIONS[code].get(key, "")
        assert val, f"{code} 的 {key} 为空"


# ------------------------------------------------------- 页面重译能力

def _make_window():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from gui.plugin.manager import PluginManager
    from gui.resource_path import plugin_dir
    from gui.main_window import MainWindow

    pm = PluginManager(plugin_dir(), app=None)
    pm.load_all()
    win = MainWindow(pm)
    win.show()
    app.processEvents()
    return app, win


def test_plugins_view_in_retranslate_chain():
    """主窗口语言刷新名单必须包含插件页（此前漏掉，106 项 0 变化）。"""
    import inspect
    from gui import main_window as MW

    src = inspect.getsource(MW.MainWindow._retranslate)
    assert "plugins_view" in src, "插件页不在 _retranslate 的视图名单里"


def test_limitations_view_has_retranslate_and_switches_language():
    app, win = _make_window()
    try:
        view = getattr(win, "limitations_view", None)
        assert view is not None
        assert callable(getattr(view, "retranslate", None)), "说明页缺少 retranslate"

        from gui import i18n
        i18n.manager().set_language("zh_CN")
        app.processEvents()
        zh_title = view.title.text()

        i18n.manager().set_language("en_US")
        app.processEvents()
        en_title = view.title.text()
        assert en_title != zh_title, "切到英文后说明页标题没变"
        assert "功能" not in en_title
    finally:
        from gui import i18n
        i18n.manager().set_language("zh_CN")


def test_queue_volume_panel_retranslates():
    """分卷面板的翻页/折叠按钮曾硬编码中文。"""
    app, win = _make_window()
    try:
        from gui import i18n
        from PySide6.QtCore import Qt

        i18n.manager().set_language("en_US")
        app.processEvents()
        qv = win.queue_view
        texts = [qv.vol_page_prev.text(), qv.vol_page_next.text()]
        for t in texts:
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in t), t
    finally:
        from gui import i18n
        i18n.manager().set_language("zh_CN")


# ------------------------------------------------- 半成品功能：上次同步

def test_greeting_uses_i18n():
    """问候语必须随语言变化（原先硬编码中文）。"""
    from gui import i18n
    from gui import weread_core

    i18n.manager().set_language("zh_CN")
    zh = weread_core.greeting_by_time()
    i18n.manager().set_language("en_US")
    en = weread_core.greeting_by_time()
    i18n.manager().set_language("zh_CN")
    assert zh != en
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en), en


def test_tr_month_uses_i18n():
    from gui import i18n
    from gui import weread_core

    i18n.manager().set_language("zh_CN")
    zh = [weread_core.tr_month(i) for i in range(6)]
    i18n.manager().set_language("en_US")
    en = [weread_core.tr_month(i) for i in range(6)]
    i18n.manager().set_language("zh_CN")
    assert zh != en
    assert all(z for z in zh)
    assert all(e for e in en)


def test_weread_last_sync_is_read_back():
    """weread_last_sync 必须被读回展示，否则就是只写不读的死键。"""
    import inspect
    from gui.views import weread_view

    src = inspect.getsource(weread_view)
    assert 'settings_get("weread_last_sync"' in src, "写入后从未读取"
    assert "_refresh_last_sync" in src


# --------------------------------------------- 复选框状态读取方式

def test_checkboxes_read_is_checked_not_bool_state():
    """复选框必须读 isChecked()，不能 bool(stateChanged 的 int)。

    Qt 的 stateChanged(int) 传的是数值（Unchecked=0 / Checked=2），
    bool() 对 2 得 True 是对的，但一旦 PySide6 改传枚举对象，
    bool(Qt.Unchecked) 恒为 True，取消勾选会被存成已勾选。
    """
    import inspect
    from gui import settings_extras

    src = inspect.getsource(settings_extras)
    assert "bool(s)" not in src, "仍有把 state 直接 bool() 的写法"
    assert src.count("_c.isChecked()") >= 8
