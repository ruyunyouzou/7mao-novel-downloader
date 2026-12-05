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


def test_nav_pages_use_transparent_root(qapp):
    """页面根容器必须透出 #appStack 主题底色，不能回退系统浅色调色板。"""
    from gui.side_nav import SideNavWidget
    from gui.style import LIGHT_QSS, QSS

    nav = SideNavWidget()
    page = QWidget()
    try:
        nav.addTab(page, "🔍  测试页")
        assert page.property("appPage") is True
        # 深浅两套 QSS 都要有这条规则，主题切换后不能只修一半
        assert '*[appPage="true"]' in QSS
        assert '*[appPage="true"]' in LIGHT_QSS
    finally:
        page.deleteLater()
        nav.close()
        nav.deleteLater()


def test_light_accent_rules_follow_selected_palette(qapp):
    """浅色 QSS 的强调用色不能再写死默认紫，换主题色时必须整体跟随。"""
    from gui.style import LIGHT_QSS, recolor_accent

    css = recolor_accent(LIGHT_QSS, "cyan")
    assert "#00838F" in css, "浅色主题深色强调没有跟随所选调色板"
    assert "#7E6AA6" not in css, "浅色 QSS 仍残留写死的默认强调色"


def test_shared_hint_color_follows_theme(qapp):
    from gui.widgets import hint_label, section_title

    app = QApplication.instance()
    old = app.property("gui_dark_theme")
    try:
        app.setProperty("gui_dark_theme", False)
        hint = hint_label("浅色提示")
        title = section_title("浅色标题")
        assert "#666666" in hint.styleSheet()
        title_css = title._text_label.styleSheet()
        assert "#00838F" in title_css or "#7E6AA6" in title_css

        app.setProperty("gui_dark_theme", True)
        hint = hint_label("深色提示")
        assert "#9a9a9a" in hint.styleSheet()
    finally:
        if old is None:
            app.setProperty("gui_dark_theme", None)
        else:
            app.setProperty("gui_dark_theme", old)


def test_book_cards_follow_selected_accent(qapp):
    """搜索卡片 hover 与元信息文字不能再写死默认紫。"""
    from gui.book_card import BookCard

    card = BookCard({"title": "换色测试", "author": "测试"})
    try:
        card.refresh_theme(False)
        card.set_accent("#26C6DA", "#00838F")
        assert "#00838F" in card.styleSheet()
        assert "#00838F" in card.meta_label.styleSheet()
        card.refresh_theme(True)
        assert "#26C6DA" in card.styleSheet()
        assert "#26C6DA" in card.meta_label.styleSheet()
    finally:
        card.deleteLater()


def test_nav_indicator_follows_selected_accent(qapp):
    """浅色主题导航指示条此前写死默认紫，换色后会与按钮漂色。"""
    from gui.side_nav import SideNavWidget

    nav = SideNavWidget()
    try:
        nav.set_accent("#00838F")
        nav.refresh_theme(False)
        assert "#00838F" in nav._indicator.styleSheet()
    finally:
        nav.close()
        nav.deleteLater()


def test_parse_notes_unescapes_literal_newlines():
    from gui.views.changelog_view import parse_notes

    notes = "6.0.28：新版说明。\\n\\n这是第二段正文。"
    blocks = parse_notes(notes)
    assert len(blocks) == 1
    ver, body = blocks[0]
    assert ver == "6.0.28"
    assert "\\n" not in body, body
    assert "\n" in body, body
