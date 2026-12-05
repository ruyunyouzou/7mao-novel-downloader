# -*- coding: utf-8 -*-
"""下载速度专项：只锁正确性与可量化的省请求行为，不声称网络倍数。"""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


def test_site_gate_reuses_store(monkeypatch):
    """闸门每次 slot() 不应重新构造 DataStore（12线程下 115ms->31ms）。"""
    from gui.wenku8_core import wenku8_reader as wr
    constructed = []

    class DummyStore:
        def settings_get(self, key, default):
            return 3

    def fake_ds():
        constructed.append(1)
        return DummyStore()

    old_store = wr._GATE_STORE
    try:
        wr._GATE_STORE = None
        monkeypatch.setattr("gui.datastore.DataStore", fake_ds)
        for _ in range(50):
            wr._SITE_GATE._configured_limit()
        # 第一次构造后一直复用
        assert len(constructed) == 1
    finally:
        wr._GATE_STORE = old_store


def test_site_gate_limit_reflects_setting_change(monkeypatch):
    """复用实例后，设置页改并发数下一次仍能读到新值。"""
    from gui.wenku8_core import wenku8_reader as wr

    values = {"v": 3}

    class DummyStore:
        def settings_get(self, key, default):
            return values["v"]

    old_store = wr._GATE_STORE
    try:
        wr._GATE_STORE = DummyStore()
        assert wr._SITE_GATE._configured_limit() == 3
        values["v"] = 2
        assert wr._SITE_GATE._configured_limit() == 2
        values["v"] = 8
        assert wr._SITE_GATE._configured_limit() == 3  # 硬顶
    finally:
        wr._GATE_STORE = old_store


def test_fanqie_page_cache_merges_duplicate_requests(monkeypatch):
    """同一书页在 TTL 内只抓一次，失败不缓存。"""
    from gui.fanqie_core import fanqie_reader as fr

    calls = []
    good = f"prefix{fr.INITIAL_STATE_MARKER}{{}}"

    def fake(url, retries=4, timeout=8):
        calls.append(url)
        return good

    old_cache = dict(fr._PAGE_CACHE)
    try:
        fr._PAGE_CACHE.clear()
        monkeypatch.setattr(fr, "_fetch_page_uncached", fake)
        url = "https://fanqienovel.com/page/123"
        assert fr.fetch_page(url) == good
        assert fr.fetch_page(url) == good
        assert len(calls) == 1
    finally:
        fr._PAGE_CACHE.clear()
        fr._PAGE_CACHE.update(old_cache)


def test_fanqie_page_cache_does_not_cache_failure(monkeypatch):
    from gui.fanqie_core import fanqie_reader as fr

    calls = []

    def fake(url, retries=4, timeout=8):
        calls.append(url)
        return "<html>拦截页</html>"

    old_cache = dict(fr._PAGE_CACHE)
    try:
        fr._PAGE_CACHE.clear()
        monkeypatch.setattr(fr, "_fetch_page_uncached", fake)
        url = "https://fanqienovel.com/page/999"
        fr.fetch_page(url)
        fr.fetch_page(url)
        assert len(calls) == 2  # 失败页每次都重抓，保留重试语义
    finally:
        fr._PAGE_CACHE.clear()
        fr._PAGE_CACHE.update(old_cache)


def test_bili_failed_retry_is_concurrent(monkeypatch):
    """哔哩失败章节补抓必须走并发池，不能回到串行 for。"""
    from gui.bili_core import source as bs
    import inspect

    src = inspect.getsource(bs.BiliBookSource.prefetch_texts)
    assert "retry_pool" in src
    assert "ThreadPoolExecutor(max_workers=retry_workers)" in src
    # 旧的串行补抓 for i in failed 已被移除（失败列表推导除外）
    assert "for i in failed:" not in src


def test_wenku8_auth_reuses_store(monkeypatch):
    """Cookie / 域名 / 线路读取不应每次请求都 new DataStore。"""
    from gui.wenku8_core import wenku8_auth as wa
    constructed = []

    class DummyStore:
        def settings_get(self, key, default=None):
            return ""

        def settings_set(self, key, value):
            pass

    def fake_ds():
        constructed.append(1)
        return DummyStore()

    old_store = wa._STORE
    try:
        wa._STORE = None
        monkeypatch.setattr("gui.datastore.DataStore", fake_ds)
        for _ in range(50):
            wa.get_cookie()
        assert len(constructed) == 1
    finally:
        wa._STORE = old_store


def test_bili_image_retry_is_concurrent(monkeypatch):
    """哔哩漏图补抓必须并发，不能回到串行 for（20 张 8s→2.8s）。"""
    from gui.bili_core import source as bs
    import inspect

    src = inspect.getsource(bs.BiliBookSource._prefetch_images)
    assert "retry_pool" in src
    assert "for url in missing:" not in src
