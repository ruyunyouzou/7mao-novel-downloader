# -*- coding: utf-8 -*-
"""高频刷新与销毁的性能回归测试（卡顿/未响应修复）。

锁定两点，防止改回会导致翻页/连续搜索时主线程阻塞的写法：
- 搜索结果重建（set_books -> dispose）必须先请求协作中断再短等待，
  不能对每张卡片干等 1.2 秒（20 张串行最坏约 24 秒 → 界面未响应）；
- 卡片状态徽章/选中态在值未变化时不重设样式（避免高频刷新无谓 polish）。
"""
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class _FakeSignal:
    def disconnect(self, *a, **k):
        pass


class _FakeLoader:
    """模拟卡在网络请求里的封面线程：记录中断请求与等待时长。"""

    def __init__(self):
        self.interruption_requested = False
        self.wait_calls = []
        self.loaded = _FakeSignal()

    def requestInterruption(self):
        self.interruption_requested = True

    def isRunning(self):
        return True

    def wait(self, ms):
        self.wait_calls.append(ms)


def test_dispose_requests_interruption_and_waits_short(qapp):
    """dispose 必须先请求中断，且等待不超过 200ms（旧值 1200ms 会卡界面）。"""
    import gui.book_card as bc

    # 用无封面数据的书构造卡片（不会自动启动 CoverLoader），再手动塞入假 loader
    card = bc.BookCard({"source": "qimao", "id": "1", "title": "t", "cover": ""})
    fake = _FakeLoader()
    card._loader = fake
    # 假对象传给 shiboken.isValid 会抛异常，dispose 内部兜底为 alive=True，
    # 正好走到 need-wait 分支，无需额外 patch。

    t0 = time.perf_counter()
    card.dispose()
    elapsed = time.perf_counter() - t0

    assert fake.interruption_requested, "dispose 必须请求协作中断，否则线程不会尽早退出"
    assert fake.wait_calls and max(fake.wait_calls) <= 200, \
        f"dispose 等待过长会造成翻页卡顿: {fake.wait_calls}"
    assert elapsed < 0.5, f"dispose 不应长时间阻塞: {elapsed:.2f}s"
    assert card._loader is None


def test_card_style_cache_skips_when_unchanged(qapp):
    """状态/选中值未变时，重复刷新不应再次触发样式重算。"""
    from gui.views.queue_view import TaskCard

    view = type("V", (), {"_bar_colors": lambda self: ("#aabbcc", True)})()
    card = TaskCard(view)

    card._apply_status("下载中", "#66bb6a", "#2e7d32", card.nations["status"])
    first_sig = card._status_sig
    # 用 spy 替换底层控件方法，值不变时应零调用
    calls = {"n": 0}

    def counted(*a, **k):
        calls["n"] += 1

    card.status_text.setText = counted
    card.status_pill.setStyleSheet = counted
    card._apply_status("下载中", "#66bb6a", "#2e7d32", card.nations["status"])
    assert calls["n"] == 0, "状态未变时不应重复 setText/setStyleSheet"
    assert card._status_sig == first_sig

    # 值变化时仍要正常更新
    card._apply_status("完成", "#66bb6a", "#2e7d32", card.nations["status"])
    assert calls["n"] > 0, "状态变化时必须刷新控件"

    # 选中态：值未变时缓存命中，直接返回（_selected_sig 已记录）
    card.set_selected(True)
    assert card._selected_sig is True
    card.set_selected(True)  # 同上值，应命中缓存直接返回
    assert card._selected_sig is True
