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


def test_原子写并发不互相踩同一临时文件(tmp_path):
    """临时文件名曾只用 os.getpid()，同进程多线程写同一文件会共用同一 tmp。

    两个文件句柄各自维护写偏移、交错覆盖，replace 出来的 JSON 半截 A 半截 B，
    解析直接报 JSONDecodeError；后到的线程还会因 tmp 已被 replace 而写入失败。
    实测 8 线程并发 8/8 失败且文件损坏。
    """
    import json
    import threading
    from gui.datastore import DataStore

    target = tmp_path / "race.json"
    errors = []

    def writer(idx):
        data = [{"i": idx, "n": n} for n in range(300)]
        for _ in range(15):
            if not DataStore._atomic_write(str(target), data):
                errors.append(f"线程 {idx} 写入失败")
                return
            try:
                with open(target, encoding="utf-8") as f:
                    got = json.load(f)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"线程 {idx} 读回失败: {exc!r}")
                return
            if len(got) != 300:
                errors.append(f"线程 {idx} 条数 {len(got)} 不等于 300")
                return

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert not [f for f in os.listdir(tmp_path) if ".tmp." in f], "不应残留临时文件"


def test_同秒且同大小的外部改动也要能读到(tmp_path):
    """settings 缓存签名曾只用 (mtime_ns, size)。

    FAT/exFAT、SMB/NFS 网络盘、部分 overlayfs 的 mtime 粒度粗，同一秒内两次
    写入 mtime 相同；同步网盘还原文件时也会保留原时间戳。此时外部改了设置
    对缓存不可见，用户表现为「设置改了不生效，重启才好」。
    """
    from gui.datastore import DataStore

    store = DataStore(str(tmp_path))
    store.settings_set("k", "old")
    path = tmp_path / "settings.json"
    st = os.stat(path)
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw.replace('"old"', '"new"'), encoding="utf-8")
    # 还原时间戳与文件大小，模拟粗粒度 mtime
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    st2 = os.stat(path)
    assert (st.st_mtime_ns, st.st_size) == (st2.st_mtime_ns, st2.st_size), "前提：元信息完全一致"

    assert store.settings_get("k") == "new", "外部已改成 new，缓存不能继续返回 old"


def test_写完设置立刻能读回(tmp_path):
    """settings_set 落盘后必须让本进程立刻读到新值（防止缓存记账错位）。"""
    from gui.datastore import DataStore

    store = DataStore(str(tmp_path))
    for i in range(5):
        store.settings_set("k", f"v{i}")
        assert store.settings_get("k") == f"v{i}"


def test_queue_update_找不到任务必须返回False(tmp_path):
    """回归：缩进错位会让「找不到任务」也返回 True，调用方误以为更新成功。

    真实副作用：`_on_progress` 走 `queue_update(save=False)` 只改内存，
    返回值错并不报错；但状态迁移（完成/失败）也依赖这个返回值判断要不要重排，
    错成 True 会让队列永远认为任务存在。
    """
    from gui.datastore import DataStore

    store = DataStore(str(tmp_path))
    assert store.queue_update("不存在的id", {"progress": 1}) is False
    assert store.queue_find("不存在的id") is None

    store.queue_add({"id": "t1", "status": "waiting"})
    assert store.queue_update("t1", {"progress": 37}, save=False) is True
    assert store.queue_find("t1")["progress"] == 37


def test_缺身份字段的书不得被误去重():
    """fuzz 并发探针发现：连续添加没有 book_id/format 的书只剩一本。

    原去重条件 ``None == None and None == None`` 把不同书误判成同一本，
    批量导入/旧数据场景下静默丢书。
    """
    ds = DataStore(tempfile.mkdtemp())
    for i in range(5):
        ds.shelf_add({"title": f"无ID书{i}", "file_path": f"/a/{i}.txt"})
    assert len(ds.shelf_all()) == 5


def test_去重仍遵循book_id加format语义():
    ds = DataStore(tempfile.mkdtemp())
    ds.shelf_add({"book_id": "b1", "format": "txt", "title": "原版"})
    ds.shelf_add({"book_id": "b1", "format": "epub", "title": "epub"})
    ds.shelf_add({"book_id": "b1", "format": "txt", "title": "更新"})
    rows = ds.shelf_all()
    assert len(rows) == 2  # txt 被更新，epub 独立
    assert {x["title"] for x in rows} == {"更新", "epub"}


def test_settings不可序列化值不得假成功():
    """fuzz 发现：settings_set(set) 磁盘写失败却更新缓存，重启后设置丢失。"""
    ds = DataStore(tempfile.mkdtemp())
    ds.settings_set("good", "v1")
    ds.settings_set("bad", {1, 2, 3})  # set 不可 JSON 序列化
    assert ds.settings_get("bad", "MISS") == "MISS"  # 内存也不该有
    assert "bad" not in json.load(open(ds.settings_path, encoding="utf-8"))
    assert DataStore(ds.base_dir).settings_get("good") == "v1"


def test_settings拒绝NaN与Infinity非标准JSON():
    ds = DataStore(tempfile.mkdtemp())
    ds.settings_set("valid", 1)  # 先建一个合法文件
    ds.settings_set("nan", float("nan"))
    ds.settings_set("inf", float("inf"))
    assert ds.settings_get("nan", "MISS") == "MISS"
    assert ds.settings_get("inf", "MISS") == "MISS"
    # 磁盘文件必须是严格 JSON（WebDAV 同步/其他工具能解析）
    raw = open(ds.settings_path, encoding="utf-8").read()
    json.loads(raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    assert json.loads(raw) == {"valid": 1}
