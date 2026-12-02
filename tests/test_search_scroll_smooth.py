# -*- coding: utf-8 -*-
"""搜索结果卡片列表的丝滑滚动回归测试。

用户反馈：搜索页滚动条生硬、一格一蹦。根因是 QListWidget 默认按「项」
（ScrollPerItem）滚动，卡片很高时滚轮一格跳整张卡。修复：改为按像素
ScrollPerPixel，让全局平滑滚动过滤器逐帧缓动；并配细圆角滚动条 + 主题自适应。

这些是 UI 配置断言，不触网、不依赖事件循环动画结果。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtWidgets import QAbstractItemView  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402

from gui.book_card import BookCardList  # noqa: E402


def test_card_list_scrolls_per_pixel():
    """按像素滚动是丝滑的基础：全局缓动动画才能逐帧推进，不再一格一跳。"""
    lst = BookCardList()
    assert lst.verticalScrollMode() == QAbstractItemView.ScrollPerPixel
    assert lst.horizontalScrollMode() == QAbstractItemView.ScrollPerPixel
    lst.deleteLater()


def test_card_list_hides_horizontal_scrollbar():
    """卡片列表只纵向滚动，横向滚动条常隐，避免占空间显廉价。"""
    lst = BookCardList()
    assert lst.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
    assert lst.verticalScrollBarPolicy() == Qt.ScrollBarAsNeeded
    lst.deleteLater()


def test_card_list_scoped_object_name():
    """统一对象名：滚动条样式只作用于搜索结果列表，不污染其他 QListWidget。"""
    lst = BookCardList()
    assert lst.objectName() == "bookCardList"
    css = lst.styleSheet()
    assert "QListWidget#bookCardList" in css
    lst.deleteLater()


def test_card_list_scrollbar_style_dark():
    """暗色主题：细条 + 圆角 + 悬停色，无箭头按钮（业界细滚动条风格）。"""
    lst = BookCardList()
    css = lst.styleSheet()
    assert "QScrollBar:vertical" in css
    assert "width: 8px" in css
    assert "border-radius: 4px" in css
    assert "#4a4a4a" in css  # 暗色 handle
    assert "add-line:vertical" in css  # 箭头隐藏
    lst.deleteLater()


def test_card_list_scrollbar_style_follows_theme():
    """主题切换后滚动条颜色同步更新，且不残留旧主题颜色。"""
    lst = BookCardList()
    assert "#4a4a4a" in lst.styleSheet()  # 默认暗色
    lst.refresh_theme(False)
    css = lst.styleSheet()
    assert "#c8c8c8" in css  # 浅色 handle
    assert "#4a4a4a" not in css
    # 主题切换不得破坏按像素滚动
    assert lst.verticalScrollMode() == QAbstractItemView.ScrollPerPixel
    lst.refresh_theme(True)
    assert "#4a4a4a" in lst.styleSheet()
    lst.deleteLater()


def test_card_list_keeps_scroll_mode_after_set_books():
    """填充书籍卡片后仍保持像素滚动（set_books 不得回退滚动模式）。"""
    lst = BookCardList()
    lst.set_books([
        {"title": "书A", "author": "作者", "cover": "", "tags": [], "intro": "简介"},
        {"title": "书B", "author": "作者", "cover": "", "tags": [], "intro": "简介"},
    ])
    assert lst.count() == 2
    assert lst.verticalScrollMode() == QAbstractItemView.ScrollPerPixel
    lst.deleteLater()
