# -*- coding: utf-8 -*-
"""回归：数据文件损坏不得静默丢数据；WebDAV 恢复后内存必须与磁盘对齐。

两处都是「不报错、数据默默错」型缺陷：

1. ``DataStore._load`` 解析失败只写一条 warning 就返回默认值，损坏文件原地不动。
   此后任意一次写入（加一本书、拖一下进度条）都会用默认值状态整份覆盖原文件，
   几百本书记录瞬间消失，且用户毫无察觉。

2. WebDAV 恢复只把文件写回磁盘，内存里的列表还是恢复前的旧数据：
   界面看不到任何变化，而下一次写入会把旧数据再写回去，等于静默回滚。
"""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from gui.datastore import DataStore


def _tmp_store() -> DataStore:
    return DataStore(tempfile.mkdtemp())


# ---------------------------------------------------------------- 损坏隔离

def test_损坏的shelf不会被默认值覆盖():
    ds = _tmp_store()
    ds.shelf_add({"book_id": "b1", "title": "第一本书", "format": "epub"})
    ds.shelf_add({"book_id": "b2", "title": "第二本书", "format": "epub"})
    good = open(ds.shelf_path, encoding="utf-8").read()
    # 模拟写盘途中被强杀：文件只剩一半
    with open(ds.shelf_path, "w", encoding="utf-8") as f:
        f.write(good[: len(good) // 2])
    broken_bytes = open(ds.shelf_path, "rb").read()

    ds2 = DataStore(ds.base_dir)
    assert ds2.shelf_all() == [], "损坏时应回退默认值，保证程序能启动"

    # 原始字节必须被完整保留下来（改名隔离，而不是删掉/覆盖）
    backups = [f for f in os.listdir(ds.base_dir) if ".corrupt-" in f]
    assert len(backups) == 1, f"应恰好生成一个隔离备份，实际 {backups}"
    assert open(os.path.join(ds.base_dir, backups[0]), "rb").read() == broken_bytes

    # 之后正常写入不能踩坏证据，也不能"复活"半截文件
    ds2.shelf_add({"book_id": "b3", "title": "第三本书", "format": "epub"})
    shelf = json.loads(open(ds.shelf_path, encoding="utf-8").read())
    assert [e["book_id"] for e in shelf] == ["b3"]
    assert open(os.path.join(ds.base_dir, backups[0]), "rb").read() == broken_bytes


def test_结构不符也会隔离():
    """顶层类型不对（例如 settings 被写成数组）同样属于损坏。"""
    ds = _tmp_store()
    with open(ds.settings_path, "w", encoding="utf-8") as f:
        json.dump([1, 2, 3], f)
    ds2 = DataStore(ds.base_dir)
    assert ds2.settings_get("theme", "default") == "default"
    assert [f for f in os.listdir(ds.base_dir) if ".corrupt-" in f], \
        "类型不符的文件也应被隔离备份"


def test_多次损坏不互相覆盖备份():
    """同一秒内损坏两次，备份名不能互相顶掉（否则第一次的原始字节丢失）。"""
    ds = _tmp_store()
    with open(ds.shelf_path, "w", encoding="utf-8") as f:
        f.write("[{broken")
    DataStore(ds.base_dir)
    with open(ds.shelf_path, "w", encoding="utf-8") as f:
        f.write("{{also broken")
    DataStore(ds.base_dir)
    backups = sorted(f for f in os.listdir(ds.base_dir) if ".corrupt-" in f)
    assert len(backups) == 2, f"第二次损坏应另起文件名，实际 {backups}"
    contents = {open(os.path.join(ds.base_dir, b), encoding="utf-8").read()
                for b in backups}
    assert contents == {"[{broken", "{{also broken"}


def test_正常文件不会被误判隔离():
    ds = _tmp_store()
    ds.shelf_add({"book_id": "b1", "title": "书", "format": "epub"})
    ds.settings_set("theme", "dark")
    ds.shelf_add({"book_id": "b2", "title": "书二", "format": "epub"})
    ds3 = DataStore(ds.base_dir)
    assert len(ds3.shelf_all()) == 2
    assert ds3.settings_get("theme") == "dark"
    assert not [f for f in os.listdir(ds.base_dir) if ".corrupt-" in f]


def test_文件不存在时不生成备份():
    ds = _tmp_store()
    assert not [f for f in os.listdir(ds.base_dir) if ".corrupt-" in f]


# ---------------------------------------------------------------- WebDAV 恢复刷新

def test_webdav恢复后重新加载内存数据():
    """恢复流程必须调用 store.__init__ 并把结果刷新到视图。"""
    src = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "src", "gui", "settings_extras.py")
    with open(src, encoding="utf-8") as f:
        code = f.read()
    # 恢复分支里必须存在「重新读取磁盘」的调用
    assert re.search(r"store\.__init__\(", code), \
        "WebDAV 恢复后必须重建 DataStore 内存状态，否则界面看不到恢复结果"
    # 且必须有视图刷新，否则用户要手动切页才发现变化
    assert "refresh()" in code, "恢复后应刷新书架/历史/队列视图"


def test_webdav恢复只重建内存而不动磁盘内容():
    """契约层验证：store.__init__ 后内存 == 磁盘（模拟恢复写入的新文件）。"""
    ds = _tmp_store()
    ds.shelf_add({"book_id": "old", "title": "旧数据", "format": "epub"})

    # 模拟 WebDAV 把远端文件直接写回磁盘
    remote = [{"book_id": "new", "title": "恢复出来的书", "format": "epub",
               "id": "x1", "added_at": "2026-01-01 00:00:00"}]
    with open(ds.shelf_path, "w", encoding="utf-8") as f:
        json.dump(remote, f, ensure_ascii=False)

    # 恢复前：内存还是旧的
    assert [e["book_id"] for e in ds.shelf_all()] == ["old"]
    # 重建后应与磁盘一致
    ds.__init__(ds.base_dir)
    assert [e["book_id"] for e in ds.shelf_all()] == ["new"]
