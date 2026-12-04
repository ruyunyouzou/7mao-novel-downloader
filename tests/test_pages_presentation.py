# -*- coding: utf-8 -*-
"""页面呈现回归：浅色主题不再出现白底白字 / 深色卡片残留。

锁定本轮修复的三个真实问题：
- 功能说明页（LimitationsView）此前写死深色常量且没接主题链，浅色下白底白字；
- Calibre / 统计页只读 store 的 theme_mode，临时切浅色（persist=False）时
  页面配色与全局 QSS 不一致；
- 更新日志把 manifest 里字面的 "\\n\\n" 当正文显示。
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class FakeMainWindow(QWidget):
    """真实 QWidget 替身：提供 store 与权威 _dark_theme。

    用真实 QWidget 才能让子页 self.window() 取到 _dark_theme。
    store 故意停留在 dark，模拟 persist=False 的临时切换。
    """

    def __init__(self, dark: bool):
        super().__init__()
        from gui.datastore import DataStore
        self.store = DataStore(str(Path(tempfile.mkdtemp()) / "store"))
        self.store.settings_set("theme_mode", "dark")
        self._dark_theme = dark


def test_limitations_light_theme_readable(qapp):
    from gui.views.limitations_view import LimitationsView

    mw = FakeMainWindow(dark=False)
    view = LimitationsView(mw)
    try:
        assert view._palette_data is not None
        # 浅色主题：卡片白底、主文字深色
        assert view._palette_data["card"] == "#ffffff"
        assert view._palette_data["text"] == "#241f2c"
        assert "#241f2c" in view.title.styleSheet()
        from PySide6.QtWidgets import QFrame
        card = view.findChildren(QFrame, "limitCard")[0]
        assert "#ffffff" in card.styleSheet(), card.styleSheet()
    finally:
        view.close()
        view.deleteLater()
        mw.close()
        mw.deleteLater()


def test_limitations_dark_theme_still_works(qapp):
    from gui.views.limitations_view import LimitationsView

    mw = FakeMainWindow(dark=True)
    view = LimitationsView(mw)
    try:
        assert view._palette_data["card"] == "#242424"
        assert view._palette_data["text"] == "#e6e6e6"
    finally:
        view.close()
        view.deleteLater()
        mw.close()
        mw.deleteLater()


def test_search_cards_inherit_light_theme_when_created(qapp):
    """浅色主题下新建搜索卡片不得残留深色样式。"""
    from gui.book_card import BookCard, BookCardList

    lst = BookCardList()
    lst.refresh_theme(False)
    lst.set_books([{"id": "1", "title": "浅色测试书", "cover": "", "source": "qimao"}])
    card = lst.itemWidget(lst.item(0))
    assert isinstance(card, BookCard)
    assert card._dark is False
    # 玻璃质感开启时是 rgba(255,255,255,.82)，关闭时是 #ffffff，二者都算浅色
    assert "#ffffff" in card.styleSheet() or "255, 255, 255" in card.styleSheet()
    assert "#2a2a2a" in card.title_label.styleSheet()
    lst.set_books([])
    lst.deleteLater()


def test_calibre_and_stats_use_main_window_dark(qapp):
    """Calibre / 统计页在 store=dark 但主窗口=light 时，应采用浅色。"""
    from gui.views.calibre_view import CalibreView
    from gui.views.stats_view import StatsView

    mw = FakeMainWindow(dark=False)
    calibre = CalibreView(mw.store, mw)
    stats = StatsView(mw.store, mw)
    try:
        calibre.apply_colors()
        stats.apply_colors()
        assert calibre._dark is False, "Calibre 未跟随主窗口浅色主题"
        assert stats.dark is False, "统计页未跟随主窗口浅色主题"
    finally:
        calibre.close()
        calibre.deleteLater()
        stats.close()
        stats.deleteLater()
        mw.close()
        mw.deleteLater()


def test_parse_notes_unescapes_literal_newlines():
    from gui.views.changelog_view import parse_notes

    notes = "6.0.28：新版说明。\\n\\n这是第二段正文。"
    blocks = parse_notes(notes)
    assert len(blocks) == 1
    ver, body = blocks[0]
    assert ver == "6.0.28"
    assert "\\n" not in body, body
    assert "\n" in body, body
