# -*- coding: utf-8 -*-
"""回归：界面「未响应」（主线程被长时间占用）类缺陷。

用户实测截图：微信读书页整窗蒙灰 + 标题栏「GUI-novel下载器 [未响应]」。
这类问题不是单点，而是一组共性模式：
1. 整表渲染里逐行做 O(n) 查询 → O(n×m)；
2. 搜索框 textChanged 每敲一个字就整表重建 → 连续输入卡死。
"""
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.datastore import DataStore


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_progress_map_一次建索引避免逐行线性扫描():
    """书架每行 progress_get 曾对整份进度线性扫描 + deepcopy。

    2000 本书 × 2000 条进度 = 400 万次比较，切回书架页/搜索筛选时主线程
    阻塞。progress_map 一次 O(m) 建索引，调用方 O(1) 取用。
    """
    store = DataStore(tempfile.mkdtemp())
    n = 2000
    for i in range(n):
        store.progress_save(f"b{i}", i % 100, 0, i % 100)

    t = time.perf_counter()
    for i in range(n):
        store.progress_get(f"b{i}")
    old = time.perf_counter() - t

    t = time.perf_counter()
    pm = store.progress_map()
    for i in range(n):
        pm.get(f"b{i}")
    new = time.perf_counter() - t

    assert len(pm) == n
    assert pm["b5"]["chapter_index"] == 5
    assert new < old / 2, f"progress_map 应至少快 2 倍（旧 {old:.3f}s / 新 {new:.3f}s）"


def test_progress_map_忽略无book_id的脏进度():
    store = DataStore(tempfile.mkdtemp())
    store._progress.append({"chapter_index": 3})  # 没有 book_id
    store._progress.append({"book_id": None, "chapter_index": 4})
    store.progress_save("ok", 1, 0, 10)
    pm = store.progress_map()
    assert set(pm) == {"ok"}


def test_书架搜索框用防抖定时器而非逐字刷新(qapp):
    from gui.views.shelf_view import ShelfView
    store = DataStore(tempfile.mkdtemp())
    store.shelf_add({"book_id": "b1", "title": "三体", "format": "txt",
                     "file_path": "/tmp/三体.txt"})
    v = ShelfView(store, None)

    # 防抖定时器存在且是单次触发
    assert hasattr(v, "_filter_timer")
    assert v._filter_timer.isSingleShot()

    # 逐字输入不应立刻整表筛选：打补丁让 _apply_filter 抛错，
    # 若 textChanged 直连它就会立刻炸；防抖版本 200ms 内不会调用。
    original = v._apply_filter
    called = []
    v._apply_filter = lambda: called.append(1)
    try:
        v.search_edit.setText("三")
        v.search_edit.setText("三体")
        v.search_edit.setText("三体全集")
        assert not called, "逐字输入必须走防抖，不能每字都整表重建"
    finally:
        v._apply_filter = original


def test_历史页搜索框也用防抖(qapp):
    from gui.views.history_view import HistoryView
    store = DataStore(tempfile.mkdtemp())
    v = HistoryView(store, None)
    assert hasattr(v, "_filter_timer")
    assert v._filter_timer.isSingleShot()

    called = []
    v._apply_filter = lambda: called.append(1)
    v.search_edit.setText("abc")
    v.search_edit.setText("abcd")
    assert not called, "历史页搜索也必须防抖"


def test_微信读书同步不在后台重绘笔记本网格(qapp):
    """仪表盘同步来几百本书时，笔记本页不可见就不该建卡片。

    原实现无条件 set_books → _render_grid → 每本一个 NotebookCard + 封面线程，
    用户在微信读书页停留时主线程被连续建控件卡死，标题栏「未响应」。
    """
    from gui.views.notebook_view import NotebookView
    store = DataStore(tempfile.mkdtemp())
    nv = NotebookView(store, None)
    nv.hide()  # 模拟：用户在微信读书页，笔记本页不可见

    books = [{"bookId": f"b{i}", "title": f"书{i}"} for i in range(300)]
    rendered = []
    nv._render_grid = lambda b: rendered.append(len(b))
    nv.apply_external_books(books)

    assert nv.books == books
    assert not rendered, "本页不可见时不得重绘卡片网格"
    assert nv._pending_render, "应标记为待渲染"

    # 切到本页时补渲染
    nv.flush_pending_books()
    assert rendered == [300]
    assert not nv._pending_render
