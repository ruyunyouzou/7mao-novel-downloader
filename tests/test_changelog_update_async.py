# -*- coding: utf-8 -*-
"""回归：更新日志页「检查更新」不得在主线程发网络请求。

原实现直接在按钮槽里调用 ``check_update(force_refresh=True)``，而它会同步
请求 manifest 并逐个尝试镜像回退，主线程最长可冻结 24s，窗口直接「未响应」。
"""
import os
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication

import gui.update_core as update_core
from gui.datastore import DataStore
from gui.views import changelog_view


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeFetcher(QThread):
    """替换掉页面构造时的远端历史抓取，避免测试真实联网。"""

    done = Signal(list)

    def run(self) -> None:
        return


def test_更新检查跑在后台线程不卡界面(qapp, monkeypatch):
    main_thread = threading.get_ident()
    called = []

    def fake_check_update(force_refresh=False):
        called.append(threading.get_ident())
        return {
            "ok": True,
            "has_update": False,
            "force": False,
            "latest": "6.1.0",
            "current": "6.1.0",
            "message": "当前已是最新版本（6.1.0）",
            "channels": [],
            "notes": "",
        }

    monkeypatch.setattr(changelog_view, "_ReleaseFetcher", _FakeFetcher)
    monkeypatch.setattr(update_core, "check_update", fake_check_update)

    view = changelog_view.ChangelogView(DataStore("/tmp/changelog_async_test"), None)

    view._check_update()
    worker = view._update_worker
    assert worker is not None, "必须启动后台 worker，而不是同步调用"
    assert not view.check_btn.isEnabled(), "检查期间按钮应禁用，防重复点击"
    assert called == [], "主线程不得直接执行 check_update"

    loop = QEventLoop()
    worker.done.connect(lambda _result: loop.quit())
    QTimer.singleShot(3000, loop.quit)
    loop.exec()
    QApplication.processEvents()

    assert len(called) == 1
    assert called[0] != main_thread, "check_update 必须在后台线程执行"
    assert view.check_btn.isEnabled(), "检查完成后按钮必须恢复可点"
    assert "当前已是最新版本" in view.status_label.text()
