# -*- coding: utf-8 -*-
"""界面流畅度回归：高频刷新路径不得做无谓的全量拷贝 / 整页重建。

覆盖两处实测卡顿源：
1. 队列定时器与进度回调每 300ms / 120ms 触发，原实现反复深拷贝整份队列、
   重建所有任务卡片；
2. settings_get() 每次都 open + json.load 整份设置文件。
"""
import json
import os
import sys
import tempfile
from unittest.mock import patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.datastore import DataStore
from gui.views.queue_view import QueueView


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _store_with_tasks(n: int = 40) -> DataStore:
    ds = DataStore(base_dir=tempfile.mkdtemp())
    for i in range(n):
        ds.queue_add({
            "book": {"id": str(i), "title": f"书{i}",
                     "desc": "长描述" * 50},
            "save_path": "/tmp", "format": "epub",
            "options": {"blob": list(range(200))},
        })
    return ds


# ------------------------------------------------------------------ 数据层

def test_queue_statuses_skips_deepcopy():
    ds = _store_with_tasks()
    states = ds.queue_statuses()
    assert len(states) == 40
    assert all(set(s) == {"id", "status"} for s in states)
    # 修改轻量快照不得影响内部队列
    states[0]["status"] = "tampered"
    assert ds.queue_statuses()[0]["status"] == "waiting"
    # 实现上完全不碰 deepcopy
    with patch("gui.datastore.deepcopy", side_effect=AssertionError("深拷贝被调用")):
        ds.queue_statuses()


def test_queue_volume_snapshot_only_carries_display_fields():
    ds = _store_with_tasks(2)
    ds.queue_update(ds.queue_all()[0]["id"], {"extra": {
        "volumes_progress": [{"name": "第1卷", "status": "done", "progress": 100}],
    }})
    snap = ds.queue_volume_snapshot()
    assert len(snap) == 1
    assert set(snap[0]) == {"book", "extra"}
    assert set(snap[0]["book"]) == {"title"}
    assert snap[0]["extra"]["volumes_progress"][0]["name"] == "第1卷"


def test_settings_cache_sees_writes_and_external_changes():
    base = tempfile.mkdtemp()
    ds = DataStore(base_dir=base)
    ds.settings_set("theme_mode", "light")
    assert ds.settings_get("theme_mode", "dark") == "light"

    # 缓存命中时不读磁盘
    with patch("gui.datastore.DataStore._load",
               side_effect=AssertionError("缓存未命中")):
        assert ds.settings_get("theme_mode") == "light"

    # 外部直接改文件（其他进程 / 备份恢复）后必须读到新值
    path = os.path.join(base, "settings.json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["theme_mode"] = "dark"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert ds.settings_get("theme_mode") == "dark"


def test_settings_cache_shared_between_instances():
    base = tempfile.mkdtemp()
    a = DataStore(base_dir=base)
    b = DataStore(base_dir=base)
    a.settings_set("accent_color", "teal")
    assert b.settings_get("accent_color") == "teal"


# ------------------------------------------------------------------ 队列页

def test_schedule_uses_lightweight_snapshot(qapp):
    ds = _store_with_tasks(3)
    v = QueueView(ds, lambda book: None)
    started = []
    with patch.object(v, "_start_task", side_effect=lambda t: started.append(t["id"])):
        with patch.object(ds, "queue_all",
                          side_effect=AssertionError("调度不应深拷贝整份队列")):
            v._schedule()
    assert len(started) == 3


def test_schedule_respects_concurrency(qapp):
    ds = _store_with_tasks(3)
    v = QueueView(ds, lambda book: None)
    ids = [t["id"] for t in ds.queue_all()]
    ds.queue_update(ids[0], {"status": "downloading"})
    v.concurrent_spin.setValue(2)
    started = []
    with patch.object(v, "_start_task", side_effect=lambda t: started.append(t["id"])):
        v._schedule()
    # 1 个在跑 + 上限 2 => 只能再启动 1 个，第三个继续等待
    assert started == [ids[1]]


def test_progress_only_updates_one_card(qapp):
    ds = _store_with_tasks(2)
    v = QueueView(ds, lambda book: None)
    v.refresh()
    tid = ds.queue_all()[1]["id"]
    with patch.object(v, "refresh", side_effect=AssertionError("进度回调不应整页刷新")):
        v._on_progress(tid, 37)
    assert v._cards[tid].pct.text() == "37%"
    assert v._cards[tid].prog_bar.value() == 37
    assert ds.queue_find(tid)["progress"] == 37


def test_volume_progress_updates_card_and_panel_without_full_refresh(qapp):
    ds = _store_with_tasks(1)
    v = QueueView(ds, lambda book: None)
    v.refresh()
    tid = ds.queue_all()[0]["id"]
    ds.queue_update(tid, {"status": "downloading"})
    vols = [{"name": "第1卷", "status": "downloading", "progress": 42, "chapters": 10}]
    with patch.object(v, "refresh", side_effect=AssertionError("卷进度不应整页刷新")):
        v._on_volume_progress(tid, vols)
    assert v._cards[tid].vol_live.text().startswith("📂 正在导出第 1/1 卷")
    assert "共 1 卷" in v.vol_panel_title.text()
    assert ds.queue_find(tid)["extra"]["volumes_progress"] == vols


def test_volume_panel_turn_uses_lightweight_snapshot(qapp):
    ds = _store_with_tasks(1)
    v = QueueView(ds, lambda book: None)
    vols = [{"name": f"第{i}卷", "status": "done", "progress": 100, "chapters": 1}
            for i in range(1, 20)]
    ds.queue_update(ds.queue_all()[0]["id"], {"extra": {"volumes_progress": vols}})
    v.refresh()
    assert v._vol_panel_page_count == 2
    with patch.object(ds, "queue_all",
                      side_effect=AssertionError("翻页不应深拷贝整份队列")):
        v._vol_panel_turn(1)
    assert v.vol_page_label.text() == "2/2"


# ------------------------------------------------------------------ 公共绘制 / 文档

def test_fallback_pixmap_cached(qapp):
    from gui.cover_helper import fallback_pixmap
    a = fallback_pixmap("缓存测试书名", 60, 80)
    b = fallback_pixmap("缓存测试书名", 60, 80)
    assert a is b
    assert fallback_pixmap("缓存测试书名", 72, 96) is not a


def test_search_cards_reused_on_batch_change(qapp):
    from gui.book_card import BookCardList
    lst = BookCardList()
    books = [{"id": str(i), "title": f"书{i}", "author": "作者",
              "cover": "", "source": "qimao", "intro": "简介" * 20,
              "tags": "玄幻,热血", "score": "9.0"} for i in range(6)]
    lst.set_books(books)
    original = [lst.itemWidget(lst.item(i)) for i in range(lst.count())]
    # 换一批：不新建卡片，只原地换数据（对象身份不变即证明复用）
    lst.set_books([dict(b, title=f"新{b['title']}") for b in books])
    assert [lst.itemWidget(lst.item(i)) for i in range(lst.count())] == original
    assert original[0].title_label.text() == "新书0"
    assert original[0].book["title"] == "新书0"


def test_search_card_count_changes_hide_without_destroy(qapp):
    from gui.book_card import BookCardList
    lst = BookCardList()
    books = [{"id": str(i), "title": f"书{i}", "cover": "", "source": "qimao"}
             for i in range(6)]
    lst.set_books(books)
    first = lst.itemWidget(lst.item(0))
    lst.set_books(books[:2])
    assert lst.count() == 6
    assert sum(not lst.item(i).isHidden() for i in range(lst.count())) == 2
    # 再变多时复用原卡片，不重新创建
    lst.set_books(books)
    assert sum(not lst.item(i).isHidden() for i in range(lst.count())) == 6
    assert lst.itemWidget(lst.item(0)) is first


def test_manual_cache_follows_file_change(tmp_path, monkeypatch):
    import gui.help_content as hc
    path = tmp_path / "使用说明书.md"
    path.write_text("第一版内容", encoding="utf-8")
    monkeypatch.setattr(hc, "manual_path", lambda: str(path))
    monkeypatch.setattr(hc, "_manual_cache", None)
    assert hc.load_manual() == "第一版内容"
    # 缓存命中：签名未变时不重复读文件
    with patch("builtins.open", side_effect=AssertionError("缓存未命中")):
        assert hc.load_manual() == "第一版内容"
    # 文件内容变化且时间戳推进后重新读取
    path.write_text("第二版内容", encoding="utf-8")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert hc.load_manual() == "第二版内容"
