# -*- coding: utf-8 -*-
"""侧边导航布局/样式回归测试。

锁定三个曾经出现在截图里的问题，防止改回去：
1. 侧栏 QSS 用 objectName 作用域（裸 `QFrame {}` 会命中 QLabel，在分组标题的
   图标/文字/箭头旁多画竖线，浅色主题下更会套出一圈圆角边框）；
2. 分组标题宽度交给布局拉伸（写死宽度时，拖动加宽侧栏后箭头会停在半路）；
3. 导航项高度不足时改为滚动，不再压扁（压扁会让相邻项半透明底色重叠成亮带）。

用独立的 SideNavWidget 构造，不依赖 MainWindow、不触网。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _make_nav():
    from gui.side_nav import SideNavWidget
    from gui.resource_path import resource_path

    nav = SideNavWidget("GUI-novel 下载器")
    labels = ["搜索", "书架", "阅读", "任务队列", "历史记录", "统计", "设置",
              "功能说明", "使用说明", "更新日志", "Calibre 书库", "微信读书",
              "书籍笔记", "插件", "示例插件"]
    for text in labels:
        nav.addTab(QWidget(), f"•  {text}")

    def icon_path(nation):
        p = resource_path("assets", "nation_icons", f"{nation}.png")
        return p if os.path.isfile(p) else ""

    nav.arrange([
        ("section", "书库管理", list(range(10)), icon_path("mondstadt")),
        ("section", "导入导出", [10, 11, 12], icon_path("liyue")),
        ("section", "插件扩展", [13, 14], icon_path("inazuma")),
    ])
    return nav


def _nav_buttons(nav):
    from gui.side_nav import NavButton

    out = []
    for i in range(nav.nav_layout.count()):
        w = nav.nav_layout.itemAt(i).widget()
        if isinstance(w, NavButton):
            out.append(w)
    return out


def _flush(qapp, rounds=8):
    for _ in range(rounds):
        qapp.processEvents()


def test_side_qss_is_object_scoped(qapp):
    """侧栏样式必须限定到 #sideNavRoot，不能再写裸 QFrame 规则。"""
    nav = _make_nav()
    qss = nav.side.styleSheet()
    assert "QFrame#sideNavRoot" in qss
    assert "QFrame {" not in qss
    assert nav.side.objectName() == "sideNavRoot"


def test_group_header_labels_have_no_border(qapp):
    """分组标题的图标/文字/箭头不能带边框（浅色全局 QSS 的卡片规则会漏进来）。"""
    nav = _make_nav()
    for header, _text in nav.section_headers():
        assert "border: none" in header.label.styleSheet()
        assert "border: none" in header.arrow.styleSheet()
        assert "border: none" in header.icon_label.styleSheet()
        assert "background: transparent" in header.styleSheet()


def test_header_width_follows_sidebar_resize(qapp):
    """拖动加宽侧栏后，分组标题与导航项一起变宽（箭头贴右）。"""
    nav = _make_nav()
    nav.resize(300, 1100)
    nav.show()
    _flush(qapp)
    nav.side.setFixedWidth(250)
    _flush(qapp)

    nav_w = nav.nav_container.width()
    for header, _text in nav.section_headers():
        assert header.width() == nav_w
    for btn in _nav_buttons(nav):
        assert btn.width() == nav_w


def test_items_not_squeezed_when_short(qapp):
    """窗口变矮时导航项保持 52px，改为出现滚动条。"""
    nav = _make_nav()
    nav.resize(300, 1100)
    nav.show()
    _flush(qapp)
    assert nav.nav_container.minimumHeight() > 0

    nav.resize(300, 420)
    _flush(qapp, 12)

    for btn in _nav_buttons(nav):
        assert btn.height() == 52, "导航项被压扁会导致半透明底色重叠成亮带"
    assert nav.nav_container.height() >= nav.nav_container.minimumHeight()
    assert nav._nav_scroll.verticalScrollBar().isVisible()


def test_indicator_shares_coordinates_with_container(qapp):
    """选中指示条挂在导航容器里，才能随滚动一起移动。"""
    nav = _make_nav()
    nav.resize(300, 700)
    nav.show()
    _flush(qapp)
    nav.setCurrentIndex(4)
    _flush(qapp)

    idx = nav.currentIndex()
    btn = nav._buttons[idx]
    assert nav._indicator.parent() is nav.nav_container
    assert nav._indicator.y() == btn.y()
    assert nav._indicator.x() == btn.x()


def test_collapse_recomputes_min_height(qapp):
    """折叠分组后列表最小高度变小（不留一大片空白/多余滚动条）。"""
    nav = _make_nav()
    nav.resize(300, 500)
    nav.show()
    _flush(qapp)
    before = nav.nav_container.minimumHeight()

    header, _text = nav.section_headers()[0]
    header.set_expanded(False)
    _flush(qapp, 12)
    after = nav.nav_container.minimumHeight()
    assert after < before, "折叠后仍按全部展开算高度，会多出空白"
    header.set_expanded(True)
    _flush(qapp, 12)
    assert nav.nav_container.minimumHeight() == before


def test_switch_page_scrolls_item_into_view(qapp):
    """切到被滚出视野的导航项时，把它滚回可见范围。"""
    nav = _make_nav()
    nav.resize(300, 360)
    nav.show()
    _flush(qapp, 12)
    bar = nav._nav_scroll.verticalScrollBar()
    assert bar.maximum() > 0

    bar.setValue(0)
    _flush(qapp)
    last = len(nav._buttons) - 1
    nav.setCurrentIndex(last)
    _flush(qapp, 12)

    btn = nav._buttons[last]
    top_left = btn.mapTo(nav._nav_scroll.viewport(), btn.rect().topLeft())
    assert 0 <= top_left.y() <= nav._nav_scroll.viewport().height()
