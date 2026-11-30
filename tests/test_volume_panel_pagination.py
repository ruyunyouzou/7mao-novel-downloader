# -*- coding: utf-8 -*-
"""底部「分卷进度总览」面板：全卷展示 + 分页 + 折叠的回归测试。

背景：面板原先硬编码 ``cells = cells[:12]``，38 卷的书只能看到前 12 卷。
现改为分页（每页 12 卷）+ 上一页/下一页 + 折叠按钮，卷的数据一只不少。
"""
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.datastore import DataStore
from gui.views.queue_view import QueueView


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def _view_with_volumes(qapp, count: int) -> QueueView:
    ds = DataStore(base_dir=tempfile.mkdtemp())
    qv = QueueView(ds, lambda book: None)
    vols = [
        {"name": f"第{i + 1}卷", "status": "done", "progress": 100, "chapters": 10}
        for i in range(count)
    ]
    ds.queue_add({
        "id": "t1", "status": "done", "progress": 100,
        "book": {"id": "1", "title": "测试书", "source": "wenku8"},
        "file_path": "", "format": "epub",
        "extra": {"volumes_progress": vols},
    })
    qv.refresh()
    return qv


def _visible_names(qv: QueueView):
    # 离屏下祖先未 show()，isVisible() 恒 False，故用 isHidden() 判断显式可见性
    return [c["name"].text() for c in qv._vol_panel_cells
            if not c["name"].isHidden()]


def test_38_volumes_are_paginated_not_truncated(qapp):
    qv = _view_with_volumes(qapp, 38)
    assert qv._vol_panel_total == 38
    assert qv._vol_panel_page_count == 4
    assert qv.vol_page_label.text() == "1/4"
    assert "共 38 卷" in qv.vol_panel_title.text()
    names = _visible_names(qv)
    assert len(names) == 12
    assert names[0] == "第1卷" and names[-1] == "第12卷"
    assert not qv.vol_page_prev.isEnabled()      # 首页无上一页
    assert qv.vol_page_next.isEnabled()
    assert not qv.vol_page_label.isHidden()      # 多页时显示翻页控件


def test_turn_pages_reaches_last_volume(qapp):
    qv = _view_with_volumes(qapp, 38)
    qv._vol_panel_turn(1)
    assert qv.vol_page_label.text() == "2/4"
    assert _visible_names(qv)[0] == "第13卷"

    qv._vol_panel_turn(1)
    qv._vol_panel_turn(1)                        # 末页：第37~38卷，共 2 卷
    assert qv.vol_page_label.text() == "4/4"
    assert not qv.vol_page_next.isEnabled()
    names = _visible_names(qv)
    assert len(names) == 2
    assert names[0] == "第37卷" and names[1] == "第38卷"

    qv._vol_panel_turn(1)                        # 越界翻页不应改变当前页
    assert qv.vol_page_label.text() == "4/4"


def test_collapse_hides_body_but_keeps_title(qapp):
    qv = _view_with_volumes(qapp, 38)
    assert not qv.vol_panel_body.isHidden()
    qv._vol_panel_toggle_collapse()
    assert qv.vol_panel_body.isHidden()
    assert "展开" in qv.vol_panel_toggle.text()
    assert qv.vol_page_next.isEnabled()          # 折叠时翻页控件仍可用
    qv._vol_panel_toggle_collapse()
    assert not qv.vol_panel_body.isHidden()
    assert "收起" in qv.vol_panel_toggle.text()


def test_single_page_hides_pager(qapp):
    qv = _view_with_volumes(qapp, 8)
    assert qv._vol_panel_page_count == 1
    assert qv.vol_page_label.isHidden()
    assert qv.vol_page_prev.isHidden() and qv.vol_page_next.isHidden()
    assert len(_visible_names(qv)) == 8
