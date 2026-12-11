# -*- coding: utf-8 -*-
"""回归：阅读进度里的脏数字不得让书「点不开」。

``progress.json`` 的数字字段是外部可写的（旧版本格式 / 用户手工编辑 /
同步合并），原实现把它们原样送进 UI：

    idx = int(prog.get("chapter_index", 0))   # "abc" → ValueError

异常在 ``open_book`` 里抛出，被上层宽泛捕获后 **界面毫无反应**，
用户看到的现象是「点这本书没反应 / 打不开」，既没有对话框也没有日志。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.datastore import DataStore


# ---------------------------------------------------------------- 数据层

def test_加载时脏进度被归一():
    base = tempfile.mkdtemp()
    ds = DataStore(base)
    with open(ds.progress_path, "w", encoding="utf-8") as f:
        json.dump([
            {"id": "1", "book_id": "k1", "chapter_index": "abc", "scroll": "x", "percent": "oops"},
            {"id": "2", "book_id": "k2", "chapter_index": -3, "scroll": -1, "percent": 250},
            {"id": "3", "book_id": "k3", "chapter_index": "12", "scroll": "34", "percent": "56.7"},
            {"id": "4", "book_id": "k4", "chapter_index": None, "scroll": None, "percent": None},
            "不是字典",
        ], f, ensure_ascii=False)
    DS = DataStore(base)
    got = {p["book_id"]: p for p in DS.progress_all()}
    assert got["k1"]["chapter_index"] == 0
    assert got["k1"]["scroll"] == 0
    assert got["k1"]["percent"] == 0.0
    assert got["k2"]["chapter_index"] == 0, "负数章节号归零"
    assert got["k2"]["percent"] == 100.0, "百分比上限 100"
    assert got["k3"]["chapter_index"] == 12, "合法字符串数字要保住语义"
    assert got["k3"]["percent"] == 56.7
    assert got["k4"]["chapter_index"] == 0
    assert "不是字典" not in [p for p in got], "非字典条目应被丢弃"


def test_保存时脏参数被归一():
    ds = DataStore(tempfile.mkdtemp())
    rec = ds.progress_save("k", "7", "12", "88.5")
    assert rec["chapter_index"] == 7 and rec["scroll"] == 12
    assert rec["percent"] == 88.5
    rec2 = ds.progress_save("k", "坏值", None, "坏值")
    assert rec2["chapter_index"] == 0 and rec2["scroll"] == 0 and rec2["percent"] == 0.0


def test_NaN与无穷不落盘():
    ds = DataStore(tempfile.mkdtemp())
    assert ds.progress_save("a", 1, 0, float("nan"))["percent"] == 0.0
    assert ds.progress_save("b", 1, 0, float("inf"))["percent"] == 0.0
    assert ds.progress_save("c", 1, 0, float("-inf"))["percent"] == 0.0


def test_章节号与滚动位置为无穷不崩溃():
    """fuzz 发现：int(float('inf')) 抛 OverflowError 让保存进度直接崩溃。

    外部可写的 progress.json 里若被同步工具/手工编辑塞入 Infinity，
    chapter_index/scroll 字段会击穿旧的 _as_int（只挡了 NaN）。
    """
    ds = DataStore(tempfile.mkdtemp())
    for bad in (float("inf"), float("-inf"), float("nan")):
        rec = ds.progress_save("k", bad, bad, 50.0)
        assert rec["chapter_index"] == 0
        assert rec["scroll"] == 0
    # 落盘后再读回也必须干净，且后续写入不会崩
    assert ds.progress_get("k")["chapter_index"] == 0
    assert ds.progress_save("k", 3, 10, 20.0)["chapter_index"] == 3


# ---------------------------------------------------------------- 视图层

def test_脏进度下阅读器能正常打开():
    """端到端：脏数据加载 + 真实打开一本书，不得抛异常。"""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])

    base = tempfile.mkdtemp()
    ds = DataStore(base)
    with open(ds.progress_path, "w", encoding="utf-8") as f:
        json.dump([{"id": "p", "book_id": "k1",
                    "chapter_index": "abc", "scroll": "-5", "percent": "oops"}], f)
    ds.__init__(base)

    book = os.path.join(base, "book.txt")
    with open(book, "w", encoding="utf-8") as f:
        for i in range(1, 4):
            f.write(f"第{i}章 标题{i}\n正文。\n" * 1)
            f.write("正文内容。\n" * 10)

    from gui.views.reader_view import ReaderView, _safe_percent
    rv = ReaderView(ds)
    rv.open_book(book, "测试书", "k1", None)   # 修复前这里抛 ValueError
    assert rv.catalog_list.currentRow() == 0
    assert _safe_percent("oops") == 0.0
    assert _safe_percent(250) == 100.0
    assert _safe_percent("56.7") == 56.7
    assert app is not None


def test_合法字符串数字仍能恢复进度():
    """归一不能把 "2" 这种合法字符串也变成 0，否则进度会丢。"""
    ds = DataStore(tempfile.mkdtemp())
    with open(ds.progress_path, "w", encoding="utf-8") as f:
        json.dump([{"id": "p", "book_id": "k", "chapter_index": "2",
                    "scroll": "40", "percent": "33.3"}], f)
    ds.__init__(ds.base_dir)
    rec = ds.progress_get("k")
    assert rec["chapter_index"] == 2 and rec["scroll"] == 40
    assert rec["percent"] == 33.3
