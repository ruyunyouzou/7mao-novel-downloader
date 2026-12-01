# -*- coding: utf-8 -*-
"""哔哩轻小说「下载提速」开关回归测试。

覆盖：
- 控制器三态（关闭=4s / 下载前开启=探测后决定 / 下载中开启=1.5s 立即生效）；
- 429 立即回退 4s + 冷却；探测异常一律回退，绝不中断下载；
- 仅哔哩插件收到控制器，其他书源零影响；下载中改 gap 下一章即生效；
- 任务卡片按钮仅哔哩显示、终态禁用、点击发信号。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ 控制器

def test_controller_default_matches_original_speed():
    from gui.bili_core.speedup import BiliSpeedController, DEFAULT_GAP
    c = BiliSpeedController()
    assert c.enabled is False
    assert c.gap == DEFAULT_GAP == 4.0


def test_controller_immediate_enable_applies_safe_gap():
    from gui.bili_core.speedup import BiliSpeedController, SAFE_GAP
    c = BiliSpeedController()
    c.set_enabled(True, immediate=True)
    assert c.enabled is True
    assert c.gap == SAFE_GAP == 1.5
    # 关闭后必须恢复原速
    c.set_enabled(False)
    assert c.enabled is False and c.gap == 4.0


def test_controller_limiter_gap_changes_immediately():
    """下载中改 gap 后，限流器下一次 wait() 读到的就是新值。"""
    from gui.bili_core.source import BiliRateLimiter
    from gui.bili_core.speedup import BiliSpeedController
    limiter = BiliRateLimiter(15, 60.0)
    c = BiliSpeedController()
    c.attach_limiter(limiter)
    assert limiter.gap == 4.0
    c.set_enabled(True, immediate=True)
    assert limiter.gap == 1.5
    c.set_enabled(False)
    assert limiter.gap == 4.0


def test_probe_only_once_and_clamped(monkeypatch):
    """探测只做一次；返回值被夹在 [1.5, 4.0]。"""
    from gui.bili_core import speedup as S
    c = S.BiliSpeedController()
    c.set_enabled(True)  # 下载前开启：gap 暂保持 4.0
    assert c.gap == 4.0
    calls = []

    def fake_probe():
        calls.append(1)
        return 0.2  # 越界值应被夹到下限

    assert c.probe_and_enable(fake_probe) == S.SAFE_GAP
    assert c.gap == S.SAFE_GAP
    c.probe_and_enable(lambda: 4.0)  # 第二次不得再探
    assert len(calls) == 1


def test_probe_failure_falls_back_to_original_speed():
    from gui.bili_core import speedup as S
    c = S.BiliSpeedController()
    c.set_enabled(True)

    def boom():
        raise RuntimeError("站点临时不可用")

    assert c.probe_and_enable(boom) == S.DEFAULT_GAP
    assert c.gap == 4.0


def test_429_falls_back_and_cooldown(monkeypatch):
    from gui.bili_core import speedup as S
    c = S.BiliSpeedController()
    c.set_enabled(True, immediate=True)
    slept = []
    monkeypatch.setattr(S.time, "sleep", lambda s: slept.append(s))
    c.on_429()
    assert c.gap == 4.0, "429 必须立即回退原速"
    c.wait_cooldown()
    assert slept and slept[0] > 0, "429 后应进入冷却"


# --------------------------------------------------------- 站点探测函数

class _Resp:
    def __init__(self, status=200, text="<html>正文</html>"):
        self.status_code = status
        self._text = text

    @property
    def text(self):
        return self._text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(str(self.status_code))


class _Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, timeout=12):
        self.calls += 1
        return self.responses.pop(0) if self.responses else _Resp()


class _Source:
    def __init__(self, urls):
        self.urls = urls

    def fetch_catalog(self, book_id, session):
        return [{"url": u} for u in self.urls]


def test_probe_returns_safe_gap_on_clean_site(monkeypatch):
    from gui.bili_core import speedup as S
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    urls = [f"https://www.bilinovel.net/novel/1/{i}.html" for i in range(10)]
    session = _Session([_Resp() for _ in range(8)])
    gap = S.probe_bili_tolerance(_Source(urls), session, "1")
    assert gap == S.SAFE_GAP
    assert session.calls == 4, "小批量探测：2 档 × 2 次"


def test_probe_falls_back_on_429(monkeypatch):
    from gui.bili_core import speedup as S
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    urls = [f"https://www.bilinovel.net/novel/1/{i}.html" for i in range(10)]
    session = _Session([_Resp(), _Resp(429)])
    assert S.probe_bili_tolerance(_Source(urls), session, "1") == S.DEFAULT_GAP


# ------------------------------------------------------------------ source

def test_source_429_notifies_controller(monkeypatch):
    """正文页撞 429 时，source 必须通知控制器回退 + 冷却。"""
    from gui.bili_core.source import BiliBookSource
    from gui.bili_core.speedup import BiliSpeedController

    src = BiliBookSource()

    class _NoWaitLimiter:
        def __init__(self):
            self.gap = 4.0

        def wait(self):
            pass

        def set_gap(self, g):
            self.gap = g

    src._limiter = _NoWaitLimiter()
    ctrl = BiliSpeedController()
    ctrl.set_enabled(True, immediate=True)
    ctrl.wait_cooldown = lambda: None  # 测试里不真等 15 秒
    src.attach_speedup(ctrl)

    class _Sess:
        def get(self, url, timeout=30):
            return _Resp(429)

    with pytest.raises(Exception):
        src._get(_Sess(), "https://www.bilinovel.net/novel/1/1.html", retries=2)
    assert ctrl.gap == 4.0, "429 后控制器必须回退原速"


# ------------------------------------------------------------------ plugin

def test_plugin_injects_controller_and_probes(monkeypatch):
    from gui.bili_core import speedup as S
    from plugins.bilinovel_downloader_plugin import BiliNovelDownloader

    calls = []
    monkeypatch.setattr(S, "probe_bili_tolerance",
                        lambda *a, **k: (calls.append(1), S.SAFE_GAP)[1])

    class _Src:
        def __init__(self):
            self.ctrl = None

        def attach_speedup(self, ctrl, fresh_run=False):
            self.ctrl = ctrl

    src = _Src()
    ctrl = S.BiliSpeedController()
    ctrl.set_enabled(True)
    BiliNovelDownloader._apply_speedup(
        {"speedup_controller": ctrl}, src, "1", _Session([]))
    assert src.ctrl is ctrl
    assert calls == [1], "开启提速应在下载前探测一次"
    assert ctrl.gap == S.SAFE_GAP


def test_plugin_ignores_speedup_when_disabled(monkeypatch):
    from gui.bili_core import speedup as S
    from plugins.bilinovel_downloader_plugin import BiliNovelDownloader

    calls = []
    monkeypatch.setattr(S, "probe_bili_tolerance",
                        lambda *a, **k: (calls.append(1), 1.5)[1])

    class _Src:
        def __init__(self):
            self.ctrl = None

        def attach_speedup(self, ctrl, fresh_run=False):
            self.ctrl = ctrl

    src = _Src()
    ctrl = S.BiliSpeedController()  # 默认关闭
    BiliNovelDownloader._apply_speedup(
        {"speedup_controller": ctrl}, src, "1", _Session([]))
    assert src.ctrl is ctrl   # 仍挂载（供下载中开启即时生效）
    assert calls == [], "未开启时绝不能探测、绝不改速"
    assert ctrl.gap == 4.0


# ------------------------------------------------------------------ worker

def _fake_downloader(captured):
    from gui.plugin.base import DownloadResult

    class _D:
        def download(self, **kwargs):
            captured.update(kwargs)
            return DownloadResult(book_id="1", title="t", success=True)

    return _D()


def test_worker_passes_controller_only_when_present():
    from gui.workers import DownloadWorker
    from gui.bili_core.speedup import BiliSpeedController

    ctrl = BiliSpeedController()
    got = {}
    DownloadWorker(_fake_downloader(got), {"id": "1", "title": "t"},
                   "/tmp/x.txt", options={}, speedup_controller=ctrl).run()
    assert got.get("speedup_controller") is ctrl

    got2 = {}
    DownloadWorker(_fake_downloader(got2), {"id": "1", "title": "t"},
                   "/tmp/x.txt", options={}).run()
    assert "speedup_controller" not in got2, "非哔哩任务不得收到该参数"


# ------------------------------------------------------------------ 卡片 UI

class FakeView:
    def _bar_colors(self):
        return ("#B39DDB", True)


def _task(source="bilinovel", status="waiting", speedup=False):
    return {"id": "t1", "book": {"title": "测试书", "source": source},
            "status": status, "progress": 0, "format": "txt",
            "created_at": "2026-12-01 22:00", "speedup": speedup}


def _visible(widget):
    return not widget.isHidden()


def test_card_button_only_for_bili_and_terminal_disabled(qapp):
    from gui.views.queue_view import TaskCard
    card = TaskCard(FakeView())
    card.update_data(_task())
    assert _visible(card.speed_btn), "哔哩任务应显示提速按钮"
    assert not card.speed_btn.isChecked()
    assert card.speed_btn.isEnabled()

    card.update_data(_task(source="wenku8"))
    assert not _visible(card.speed_btn), "非哔哩任务不得显示按钮"

    card.update_data(_task(status="done"))
    assert not card.speed_btn.isEnabled(), "已完成任务应禁用按钮"


def test_card_button_emits_toggle(qapp):
    from gui.views.queue_view import TaskCard
    card = TaskCard(FakeView())
    card.update_data(_task(speedup=True))
    assert card.speed_btn.isChecked()
    seen = []
    card.speedup_toggled.connect(lambda tid, on: seen.append((tid, on)))
    card.speed_btn.click()
    assert seen == [("t1", False)]


# ------------------------------------------------------------ QueueView 接线

def test_queue_toggle_waiting_vs_running(qapp, tmp_path):
    """等待中开启=下载时探测；下载中开启=立即 1.5s；非哔哩任务不创建控制器。"""
    from gui.datastore import DataStore
    from gui.views.queue_view import QueueView

    store = DataStore(base_dir=str(tmp_path))
    view = QueueView(store, lambda book: None)
    view._timer.stop()
    try:
        task = store.queue_add({
            "book": {"id": "1", "title": "测试书", "source": "bilinovel"},
            "save_path": str(tmp_path), "format": "txt"})
        tid = task["id"]

        # 等待中开启：保持原速，等真正下载时再探测
        view._on_speedup_toggled(tid, True)
        assert store.queue_find(tid).get("speedup") is True
        ctrl = view._speed_controllers[tid]
        assert ctrl.enabled is True and ctrl.gap == 4.0

        # 模拟正在下载：关闭→原速；再开启→立即 1.5s
        class _Runner:
            def isFinished(self):
                return False
        view._runners[tid] = _Runner()
        view._on_speedup_toggled(tid, False)
        assert ctrl.gap == 4.0
        view._on_speedup_toggled(tid, True)
        assert ctrl.gap == 1.5, "下载中开启必须立即生效（下一章即提速）"

        # 非哔哩任务：按钮信号即使误发也不得创建控制器
        t2 = store.queue_add({
            "book": {"id": "2", "title": "别的书", "source": "wenku8"},
            "save_path": str(tmp_path), "format": "txt"})
        view._on_speedup_toggled(t2["id"], True)
        assert t2["id"] not in view._speed_controllers
    finally:
        view._timer.stop()
        view.close()
        view.deleteLater()


def test_plugin_download_success_with_speedup(tmp_path, monkeypatch):
    """开启提速后整本下载链路仍完整走通并返回成功结果。"""
    import plugins.bilinovel_downloader_plugin as bp
    from gui.bili_core import speedup as S
    from gui.bili_core.speedup import BiliSpeedController

    class FakeSource:
        def __init__(self):
            self.ctrl = None
            self.closed = False

        def _session(self):
            return None

        def cover_bytes(self, book_id, session):
            return b"ORIGINAL"

        def attach_speedup(self, ctrl, fresh_run=False):
            self.ctrl = ctrl

        def close(self):
            self.closed = True

    made = []

    def fake_build_txt(**kw):
        made.append(kw)
        return {"file_path": "x.epub", "chapters": 3, "total": 3,
                "title": "测试书", "author": ""}

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    monkeypatch.setattr("gui.qimao_core.build_txt", fake_build_txt, raising=False)
    monkeypatch.setattr(S, "probe_bili_tolerance", lambda *a, **k: S.SAFE_GAP)

    ctrl = BiliSpeedController()
    ctrl.set_enabled(True)
    result = bp.BiliNovelDownloader().download(
        "2388", str(tmp_path), fmt="epub", progress_cb=lambda p: None,
        title="测试书", speedup_controller=ctrl)

    assert result.success is True
    assert result.file_path == "x.epub"
    assert len(made) == 1, "提速不得触发重复下载"


def test_plugin_skips_probe_for_short_chapter_range(monkeypatch):
    """小范围下载跳过探测、直接套安全档，避免探测开销让小书变慢。"""
    from gui.bili_core import speedup as S
    from plugins.bilinovel_downloader_plugin import BiliNovelDownloader

    calls = []
    monkeypatch.setattr(S, "probe_bili_tolerance",
                        lambda *a, **k: (calls.append(1), 4.0)[1])

    class _Src:
        def attach_speedup(self, ctrl, fresh_run=False):
            pass

    ctrl = S.BiliSpeedController()
    ctrl.set_enabled(True)
    BiliNovelDownloader._apply_speedup(
        {"speedup_controller": ctrl, "start_chapter": 1, "end_chapter": 3},
        _Src(), "1", _Session([]))
    assert calls == [], "3 章任务不应做站点探测"
    assert ctrl.gap == S.SAFE_GAP, "跳过探测时直接套安全档"
