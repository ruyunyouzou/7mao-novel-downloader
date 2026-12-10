# -*- coding: utf-8 -*-
"""回归：大表格 / 大卡片流的「未响应 + 闪退」根治。

实测 PySide6 6.12.0：
  - QTableWidget.setItem 累计约 300 个 item 就 Fatal error: none_dealloc；
  - 50000 行 QAbstractTableModel 按需取数仍稳定；
  - HistoryView 一次性建 3000 张卡片（约 4.5 万个 QWidget）耗时 4.5 秒，
    分批渲染 100 张后降到 0.15 秒。

本文件锁死两条修复：表格虚拟化 + 历史卡片分批渲染。
"""
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from gui.datastore import DataStore
from gui.virtual_table import VirtualTableModel


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_虚拟化模型_五万行不预建item(qapp):
    """set_rows 只换列表引用，不创建任何 Qt item；data() 按需返回。"""
    m = VirtualTableModel(
        ["标题", "作者"],
        [lambda r, i: r["title"], lambda r, i: r["author"]],
    )
    rows = [{"title": f"书{i}", "author": f"作者{i}"} for i in range(50000)]
    t = time.perf_counter()
    m.set_rows(rows)
    dt = time.perf_counter() - t

    assert dt < 1.0, f"set_rows 不该逐行建对象，实测 {dt:.3f}s"
    assert m.rowCount() == 50000
    assert m.columnCount() == 2
    assert m.data(m.index(49999, 0), Qt.DisplayRole) == "书49999"
    assert m.data(m.index(123, 1), Qt.DisplayRole) == "作者123"
    assert m.headerData(0, Qt.Horizontal, Qt.DisplayRole) == "标题"
    assert m.row_at(50000) is None


def test_虚拟化模型_set_headers后表头更新(qapp):
    m = VirtualTableModel(["旧"], [lambda r, i: r])
    m.set_headers(["新"])
    assert m.headerData(0, Qt.Horizontal, Qt.DisplayRole) == "新"


def test_书架用虚拟化模型且选中能取回条目(qapp):
    from gui.views.shelf_view import ShelfView
    store = DataStore(tempfile.mkdtemp())
    for i in range(350):  # 超过旧版 300 行崩溃阈值
        store.shelf_add({"book_id": f"b{i}", "title": f"小说{i}",
                         "author": "作者", "format": "txt",
                         "file_path": f"/tmp/{i}.txt"})
    view = ShelfView(store)
    assert isinstance(view._model, VirtualTableModel)
    assert view._model.rowCount() == 350

    # 选中第 7 行，_current_entry 必须取回对应条目（不是错位/空）
    view.table.selectRow(7)
    entry = view._current_entry()
    assert entry is not None and entry.get("book_id") == "b7"


def test_历史页分批渲染且加载更多(qapp):
    from gui.views.history_view import HistoryView
    store = DataStore(tempfile.mkdtemp())
    for i in range(350):
        store.history_add({"title": f"小说{i}", "success": i % 2 == 0})
    view = HistoryView(store)

    # 首次只建一页卡片，不是 350 张
    assert len(view._cards) == HistoryView.PAGE_SIZE
    # 父窗口在测试里未 show()，isVisible() 恒 False，改判隐藏标志
    assert not view.btn_more.isHidden()
    assert "250" in view.btn_more.text()

    view._load_more()
    assert len(view._cards) == HistoryView.PAGE_SIZE * 2

    # 筛选条件变化后回到第一页
    view._visible_limit = HistoryView.PAGE_SIZE * 3
    view._on_result_filter_changed(1)  # 只看成功
    assert view._visible_limit == HistoryView.PAGE_SIZE
    assert len(view._cards) == HistoryView.PAGE_SIZE


def test_历史卡片重复刷新不重复update(qapp):
    """回归 none_dealloc：同一批卡片被反复 update 会触发 C 扩展致命错误。

    卡片用 _data_sig 缓存挡住未变化的更新：重复 refresh 后签名不变；
    数据真变化后签名必须跟着变（否则进度/状态会显示旧值）。
    """
    from gui.views.history_view import HistoryView
    store = DataStore(tempfile.mkdtemp())
    store._history.extend({"id": f"h{i}", "title": f"小说{i}", "success": True}
                          for i in range(120))
    view = HistoryView(store)

    card = view._cards["h0"]
    sig_before = card._data_sig
    assert sig_before is not None

    # 同样数据反复刷新：签名不变（内部 update_data 整段跳过）
    view._apply_filter()
    view._apply_filter()
    assert card._data_sig == sig_before

    # 数据真的变化时必须更新签名（直接改内存，历史无 update 接口）
    store._history[0]["success"] = False
    view.refresh()
    assert card._data_sig != sig_before, "数据变化的卡片必须重新 update"


def test_队列任务活跃项优先且分批(qapp):
    from gui.views.queue_view import QueueView
    store = DataStore(tempfile.mkdtemp())
    for i in range(250):
        store.queue_add({"id": f"t{i}", "book_id": f"b{i}", "title": f"小说{i}",
                         "status": "done" if i < 200 else "downloading"})
    view = QueueView(store, lambda book: None)
    assert len(view._cards) == QueueView.PAGE_SIZE
    # 活跃任务（downloading，t200~t249）必须排在前面、全可见
    assert view._cards.get("t200") is not None
    assert view._cards.get("t249") is not None
    # 超出第一页的已完成任务（t100 之后）不在可见范围
    assert view._cards.get("t150") is None


def test_搜索结果表用虚拟化模型(qapp):
    from gui.main_window import MainWindow
    from gui.plugin.manager import PluginManager
    mw = MainWindow(PluginManager(os.path.join(ROOT, "src", "plugins")))
    assert isinstance(mw.result_model, VirtualTableModel)
    rows = [{"title": f"书{i}", "author": "作者", "id": f"b{i}"}
            for i in range(1000)]
    mw.result_model.set_rows(rows)
    assert mw.result_model.rowCount() == 1000
    assert mw.result_model.data(
        mw.result_model.index(999, 0), Qt.DisplayRole) == "书999"
