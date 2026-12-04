# -*- coding: utf-8 -*-
"""回归：后台线程异常时必须照常发完成信号。

此前 _UpdateWorker / _ScrapeWorker / _SilentUpdateWorker / UploadWorker 的
run() 没有异常保护。网络或解析一抛异常，线程静默死亡、done/finished 永不
发出，界面状态栏会永远停在「正在检查…/正在导入…」，按钮一直禁用。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_update_worker_emits_done_on_exception(qapp, monkeypatch):
    import gui.settings_extras as se
    import gui.update_core as uc

    def boom(**kwargs):
        raise RuntimeError("DNS 挂了")

    monkeypatch.setattr(uc, "check_update", boom)
    w = se._UpdateWorker()
    got = []
    w.done.connect(lambda r: got.append(r))
    w.run()
    assert len(got) == 1
    assert got[0]["ok"] is False
    assert got[0]["has_update"] is False
    assert "DNS 挂了" in got[0]["message"]


def test_scrape_worker_emits_done_on_exception(qapp, monkeypatch):
    import gui.metadata as md
    import gui.settings_extras as se
    from gui.datastore import DataStore

    def boom(*args, **kwargs):
        raise RuntimeError("解析炸了")

    monkeypatch.setattr(md, "scrape_many", boom)
    w = se._ScrapeWorker(DataStore(tempfile.mkdtemp()))
    got = []
    w.done.connect(lambda r: got.append(r))
    w.run()
    assert len(got) == 1
    assert got[0]["ok"] == 0
    assert got[0]["fail"] == 1


def test_upload_worker_emits_finished_on_exception(qapp, monkeypatch):
    import gui.views.weread_view as wv

    def boom(*args, **kwargs):
        raise RuntimeError("上传器初始化失败")

    monkeypatch.setattr(wv, "WeReadUploader", boom)
    w = wv.UploadWorker("cookie", ["/tmp/a.epub"])
    results = []
    msgs = []
    w.finished.connect(lambda r: results.append(r))
    w.message.connect(lambda m: msgs.append(m))
    w.run()
    # finished 只发一次，参数是一个结果列表
    assert len(results) == 1
    assert len(results[0]) == 1
    assert results[0][0]["success"] is False
    assert any("导入中断" in m for m in msgs)


def test_upload_worker_success_still_emits_results(qapp, monkeypatch):
    import gui.views.weread_view as wv

    class FakeUploader:
        def __init__(self, cookie, mobile_session=None):
            pass

        def upload(self, path, cb):
            if cb:
                cb(100)
            return {"success": True, "message": "ok"}

    monkeypatch.setattr(wv, "WeReadUploader", FakeUploader)
    w = wv.UploadWorker("cookie", ["/tmp/a.epub", "/tmp/b.epub"])
    results = []
    w.finished.connect(lambda r: results.append(r))
    w.run()
    assert len(results) == 1
    items = results[0]
    assert len(items) == 2
    assert all(r["success"] for r in items)
    assert [r["file"] for r in items] == ["/tmp/a.epub", "/tmp/b.epub"]
