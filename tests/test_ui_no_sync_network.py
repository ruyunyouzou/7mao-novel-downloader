# -*- coding: utf-8 -*-
"""回归：书 ID 直达 / 批量下载不得在 UI 线程发同步网络请求。

原实现 _load_book_by_id / _bulk_download 在 UI 线程里循环调用 _book_from_id，
后者对每个 ID 发 fetch_detail / fetch_cover / get_book_info 网络请求。
批量 20 本 = 20 次串行网络请求，主线程冻结几十秒，Windows「未响应」。
"""
import os
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from gui.workers import BookIdResolveWorker


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _wait_finished(worker, timeout_ms=3000):
    """启动 worker 并用事件循环等到它真正结束（跨线程信号才正确送达）。"""
    loop = QEventLoop()
    worker.finished_run.connect(loop.quit)
    QTimer.singleShot(timeout_ms, loop.quit)
    worker.start()
    if worker.isRunning():
        loop.exec()
    worker.wait(500)


def test_resolver_在后台线程执行不占主线程(qapp):
    main_thread = threading.get_ident()
    resolver_threads = []

    def resolver(bid, src):
        resolver_threads.append(threading.get_ident())
        return {"id": bid}

    w = BookIdResolveWorker(resolver, [("b1", ""), ("b2", ""), ("b3", "")], None)
    got = []
    w.one_done.connect(lambda b, bid, src: got.append(bid))
    _wait_finished(w)

    assert len(got) == 3
    assert resolver_threads, "resolver 至少被调用一次"
    assert all(t != main_thread for t in resolver_threads), \
        "resolver 必须在 worker 线程执行，不能占主线程"


def test_单本失败不影响其他(qapp):
    def resolver(bid, src):
        if bid == "bad":
            raise ValueError("模拟解析失败")
        return {"id": bid}

    w = BookIdResolveWorker(resolver, [("ok1", ""), ("bad", ""), ("ok2", "")], None)
    done, failed = [], []
    w.one_done.connect(lambda b, bid, src: done.append(bid))
    w.one_failed.connect(lambda err, bid: failed.append(bid))
    _wait_finished(w)

    assert done == ["ok1", "ok2"]
    assert failed == ["bad"]


def test_取消后不再解析(qapp):
    calls = []

    def resolver(bid, src):
        calls.append(bid)
        return {"id": bid}

    w = BookIdResolveWorker(resolver, [("b1", ""), ("b2", "")], None)
    w.start()
    w.requestInterruption()  # start 之后请求中断
    w.wait(1000)

    # 中断请求在 start 后发出，可能已解析 0~1 本；关键是 worker 能干净退出
    assert not w.isRunning(), "worker 应能响应中断并退出"
    assert len(calls) <= 1, "中断后不应继续解析剩余项"
