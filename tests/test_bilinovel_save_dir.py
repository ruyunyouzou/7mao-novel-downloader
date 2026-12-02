"""哔哩轻小说独立保存目录的设置页与按书源分流回归测试。

后端（属性 / resolve_save_dir / _choose_save_dir 映射）此前已具备，
本文件锁定「设置页有对应 UI 行」+「三语键对齐」+「选择后持久化且不影响其他书源」。
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))


def _make_window(qt_app_session, monkeypatch):
    from gui.main_window import MainWindow
    from gui.plugin.manager import PluginManager
    w = MainWindow(PluginManager(os.path.join(ROOT, "src", "plugins")))
    monkeypatch.setattr(w, "close", lambda: None)  # 测试收尾只 deleteLater
    return w


def test_settings_page_has_bilinovel_row(qt_app_session, monkeypatch):
    w = _make_window(qt_app_session, monkeypatch)
    try:
        assert w.set_bilinovel_dir_label.text() == "哔哩轻小说保存目录"
        assert w.settings_bilinovel_path.text() == w.bilinovel_save_dir
        assert w.settings_bilinovel_choose_btn.text() == "选择目录…"
        assert w.bilinovel_save_dir.endswith("哔哩轻小说")
    finally:
        w.deleteLater()


def test_resolve_save_dir_bilinovel_aliases(qt_app_session, monkeypatch):
    w = _make_window(qt_app_session, monkeypatch)
    try:
        for source in ("bilinovel", "bili", "linovelib", "哔哩轻小说"):
            assert w.resolve_save_dir(source) == w.bilinovel_save_dir
        # 其他书源必须各自保持原目录
        assert w.resolve_save_dir("qimao") == w.default_save_dir
        assert w.resolve_save_dir("fanqie") == w.fanqie_save_dir
        assert w.resolve_save_dir("wenku8") == w.wenku8_save_dir
        assert w.resolve_save_dir("") == w.default_save_dir
    finally:
        w.deleteLater()


def test_choose_bilinovel_dir_persists_and_updates_label(qt_app_session, monkeypatch, tmp_path):
    from gui import filedialogs as _fd

    w = _make_window(qt_app_session, monkeypatch)
    original = w.store.settings_get("bilinovel_save_dir", "")
    chosen = str(tmp_path / "我的哔哩书")
    os.makedirs(chosen)
    monkeypatch.setattr(_fd, "select_directory", lambda *a, **k: chosen)
    try:
        before = (w.default_save_dir, w.fanqie_save_dir, w.wenku8_save_dir)
        w._choose_save_dir("bilinovel")
        assert w.bilinovel_save_dir == chosen
        assert w.settings_bilinovel_path.text() == chosen
        assert w.store.settings_get("bilinovel_save_dir") == chosen
        assert w.resolve_save_dir("bili") == chosen
        assert (w.default_save_dir, w.fanqie_save_dir, w.wenku8_save_dir) == before
    finally:
        if original:
            w.store.settings_set("bilinovel_save_dir", original)
        else:
            w.store.settings_set("bilinovel_save_dir", "")
        w.deleteLater()


def test_three_languages_have_bilinovel_dir_key():
    from gui.i18n import TRANSLATIONS, LANG_ZH, LANG_EN, LANG_RU
    assert "set.bilinovel_dir" in TRANSLATIONS[LANG_ZH]
    assert "set.bilinovel_dir" in TRANSLATIONS[LANG_EN]
    assert "set.bilinovel_dir" in TRANSLATIONS[LANG_RU]
    assert set(TRANSLATIONS[LANG_ZH]) == set(TRANSLATIONS[LANG_EN]) == set(TRANSLATIONS[LANG_RU])
