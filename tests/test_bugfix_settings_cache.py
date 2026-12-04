# -*- coding: utf-8 -*-
"""回归：settings 缓存不得把内部可变对象暴露给调用方。

起因：给 settings_get 加进程级缓存后，返回值从「每次新建的副本」变成
「缓存里的同一个 dict」。番茄元数据覆盖表会 data.pop() / data[bid]=...
直接改它，导致内存被改而磁盘未变；重启后值又跳回去。这里锁住 API 契约。
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from gui.datastore import DataStore


def _disk_value(base: str, key: str):
    with open(os.path.join(base, "settings.json"), "r", encoding="utf-8") as f:
        return json.load(f).get(key)


def test_settings_get_returns_detached_copy():
    base = tempfile.mkdtemp()
    ds = DataStore(base)
    ds.settings_set("nested", {"a": 1, "items": [1, 2]})

    got = ds.settings_get("nested")
    got["a"] = 999
    got["items"].append(3)
    got["new"] = "injected"

    assert ds.settings_get("nested") == {"a": 1, "items": [1, 2]}
    assert _disk_value(base, "nested") == {"a": 1, "items": [1, 2]}
    # 共享缓存的其它实例也不能被污染
    assert DataStore(base).settings_get("nested") == {"a": 1, "items": [1, 2]}


def test_settings_set_detaches_caller_value():
    base = tempfile.mkdtemp()
    ds = DataStore(base)
    payload = {"a": 1}
    ds.settings_set("k", payload)
    payload["a"] = 2
    payload["b"] = 3
    assert ds.settings_get("k") == {"a": 1}
    assert _disk_value(base, "k") == {"a": 1}


def test_meta_override_remove_does_not_corrupt_cache(monkeypatch):
    """真实调用方：番茄覆盖表 pop 后必须与磁盘保持一致。"""
    from gui.fanqie_core import meta_override

    base = tempfile.mkdtemp()
    ds = DataStore(base)
    monkeypatch.setattr(meta_override, "_store", lambda: ds)

    meta_override.set_override("123", title="App 书名")
    assert meta_override.get_override("123")["title"] == "App 书名"
    meta_override.remove_override("123")
    assert meta_override.get_override("123") == {}
    with open(os.path.join(base, "settings.json"), "r", encoding="utf-8") as f:
        assert json.load(f).get("fanqie_meta_overrides", {}) == {}


def test_two_instances_do_not_share_mutable_values():
    base = tempfile.mkdtemp()
    a = DataStore(base)
    b = DataStore(base)
    a.settings_set("shared", {"v": 1})
    val = b.settings_get("shared")
    val["v"] = 100
    assert a.settings_get("shared") == {"v": 1}
