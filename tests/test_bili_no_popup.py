# -*- coding: utf-8 -*-
"""哔哩搜索「不弹窗」回归测试。

用户反馈：搜索时弹出内嵌验证框、且白屏无反应，等了很久。要求：
- 搜索一律在搜索框发起、结果回填主界面，绝不自动弹验证框；
- 验证是顶部「哔哩验证」独立入口（像文库8登录），由用户主动打开；
- 未验证 / 验证过期 / 失败只用主界面文字提示，不弹任何模态框。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


class _Signal:
    def __init__(self):
        self._slots = []

    def connect(self, slot):
        self._slots.append(slot)

    def emit(self, *args):
        for s in list(self._slots):
            s(*args)


class _FakeWorker:
    def __init__(self, *a, **kw):
        self.finished = _Signal()
        self.need_captcha = _Signal()
        self.failed = _Signal()
        self.started = False

    def start(self):
        self.started = True


class _FakeBtn:
    def setEnabled(self, v):
        self.enabled = v


class _FakeText:
    def __init__(self):
        self.text = ""

    def setText(self, t):
        self.text = str(t)

    def setPlainText(self, t):
        self.text = str(t)


class _FakeSelf:
    """轻量替身：具备 _start_bili_web_search 用到的全部属性。"""

    def __init__(self, verified=False):
        import gui.main_window as mw
        self._verified = verified
        self._search_gen = 1
        self._search_page = 1
        self._bili_last_request_at = 0.0  # 节流：上次实际发请求时间
        self.search_btn = _FakeBtn()
        self.refresh_btn = _FakeBtn()
        self.result_title = _FakeText()
        self.result_hint = _FakeText()
        self.detail_text = _FakeText()
        self.detail_download_btn = _FakeBtn()
        self.logs = []
        self.hints = []
        self._MainWindow = mw.MainWindow

    def _bili_verified_recently(self):
        return self._verified

    def _mark_bili_verified(self):
        self._verified = True

    def _bili_search_hint(self, msg):
        self.hints.append(msg)
        self.result_hint.setText(msg)

    def _bili_start_throttled(self, worker, gen):
        # 走真实的节流方法（fake 已提供 _bili_last_request_at / _search_gen）
        self._MainWindow._bili_start_throttled(self, worker, gen)

    def _on_search_done(self, results, gen):
        self.done = (results, gen)

    def log(self, msg):
        self.logs.append(msg)


def _call(fake, monkeypatch):
    """调用真实方法，并把对话框构造替换成会失败的探针（一旦被调用即测试失败）。"""
    def _boom(*a, **kw):
        raise AssertionError("搜索流程不允许弹出 BiliVerifyDialog")

    import gui.bili_web_search as bws
    monkeypatch.setattr(bws, "BiliVerifyDialog", _boom, raising=False)
    # 主窗口方法内部 from .bili_web_search import BiliVerifyDialog，走同一模块属性
    fake._MainWindow._start_bili_web_search(fake, "异世界", 1)


def test_unverified_search_shows_hint_not_dialog(qapp, monkeypatch):
    """未验证时：只给文字提示引导点顶部按钮，不启动浏览器、不弹窗。"""
    import gui.bili_web_search as bws

    fake = _FakeSelf(verified=False)
    started = []

    class W(_FakeWorker):
        def start(self):
            started.append(1)

    monkeypatch.setattr(bws, "BiliWebSearch", W)
    _call(fake, monkeypatch)

    assert not started, "未验证时不应启动后台浏览器（避免空等/白屏）"
    assert fake.hints and "哔哩验证" in fake.hints[0]
    assert "顶部" in fake.hints[0]
    assert fake.search_btn.enabled is True


def test_verified_search_uses_background_worker(qapp, monkeypatch):
    """已验证时：启动后台浏览器搜索，结果回填，全程无对话框。"""
    import gui.bili_web_search as bws

    fake = _FakeSelf(verified=True)
    started = []

    class W(_FakeWorker):
        def start(self):
            started.append(1)

    monkeypatch.setattr(bws, "BiliWebSearch", W)
    _call(fake, monkeypatch)

    assert started, "已验证时应启动后台搜索"
    assert fake._bili_search_worker is not None


def test_need_captcha_path_has_no_dialog(qapp, monkeypatch):
    """验证中途过期：need_captcha 只给文字提示，绝不弹验证框。"""
    import gui.bili_web_search as bws

    fake = _FakeSelf(verified=True)
    holders = {}

    class W(_FakeWorker):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            holders["w"] = self

    monkeypatch.setattr(bws, "BiliWebSearch", W)
    _call(fake, monkeypatch)

    # 触发 need_captcha 信号，验证不弹对话框、只写提示
    holders["w"].need_captcha.emit()
    assert any("验证已过期" in h for h in fake.hints)
    assert fake.search_btn.enabled is True


def test_failed_path_has_no_messagebox(qapp, monkeypatch):
    """后台失败：只写文字提示，不弹 QMessageBox。"""
    import gui.bili_web_search as bws
    import PySide6.QtWidgets as qw

    def _boom(*a, **kw):
        raise AssertionError("不允许弹 QMessageBox")

    monkeypatch.setattr(qw.QMessageBox, "critical", _boom, raising=False)

    fake = _FakeSelf(verified=True)
    holders = {}

    class W(_FakeWorker):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            holders["w"] = self

    monkeypatch.setattr(bws, "BiliWebSearch", W)
    _call(fake, monkeypatch)

    holders["w"].failed.emit("搜索超时")
    assert any("搜索失败" in h for h in fake.hints)


def test_bili_search_throttled_delay_and_cancel(qapp, monkeypatch):
    """站点5秒间隔：不足间隔时延迟启动；延迟期间代次变化则取消旧请求。"""
    import time
    import gui.main_window as mw

    fake = _FakeSelf(verified=True)
    started = []

    class W(_FakeWorker):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.cancelled = False

        def start(self):
            started.append("start")

        def deleteLater(self):
            self.cancelled = True

    w = W()
    # 距上次请求 0 秒 → 应走延迟分支
    fake._bili_last_request_at = time.monotonic()
    captured = {}
    real_single_shot = mw.QTimer.singleShot

    def fake_shot(ms, cb):
        captured["ms"] = ms
        captured["cb"] = cb

    monkeypatch.setattr(mw.QTimer, "singleShot", fake_shot)
    try:
        mw.MainWindow._bili_start_throttled(fake, w, gen=7)
        assert captured.get("ms", 0) > 5000, "不足5.5秒应延迟启动"
        assert not started, "延迟期间不应立即启动"

        # 代次变化 → 旧请求应被取消（deleteLater）
        fake._search_gen = 8
        captured["cb"]()
        assert w.cancelled is True, "代次变化后旧 worker 应被丢弃"
        assert not started, "被取消的请求不应启动"
    finally:
        monkeypatch.setattr(mw.QTimer, "singleShot", real_single_shot)


def test_verify_dialog_has_timeout_and_retry(qapp):
    """验证框有加载超时看门狗 + 重试按钮，白屏不会再无反应。"""
    from gui.bili_web_search import BiliVerifyDialog

    dlg = BiliVerifyDialog()
    try:
        assert hasattr(dlg, "_load_timer")
        assert dlg._load_timer.isActive()
        assert hasattr(dlg, "retry_btn")
        assert dlg.retry_btn.text() == "重试加载"
        # 模拟加载失败：应给出可见提示，不静默返回
        dlg._on_loaded(False)
        assert "加载失败" in dlg.status.text()
    finally:
        dlg.close()


def test_bili_search_hint_full_text_only_in_wrapping_label(qapp):
    """未验证长提示：完整文案只写可换行的 result_hint，其余控件/状态栏写简短版。

    修复前：同一段 120 字提示同时写进 result_hint（单行截断）、detail_text、
    底部 status_label（单行截断），界面上重复出现两截被截断的长文字。
    """
    import gui.main_window as mw

    fake = _FakeSelf(verified=False)
    fake.status_label = _FakeText()

    def _log(msg):
        fake.logs.append(msg)
        fake.status_label.setText(msg)  # 对齐真实 MainWindow.log 行为

    fake.log = _log
    long_msg = ("哔哩轻小说搜索需要先完成一次人工验证（站点有图片验证码）。"
                "请点击窗口顶部「哔哩验证」按钮，在打开的浏览器里搜索任意关键词、"
                "手动完成验证码，看到搜索结果后点「我已完成验证」；"
                "之后 30 分钟内直接在搜索框搜索即可，结果会显示在这里，不会弹窗。")

    mw.MainWindow._bili_search_hint(fake, long_msg)

    # result_hint 承载完整文案（真实控件开启了自动换行）
    assert fake.result_hint.text == long_msg
    # 详情区与底部状态栏只写简短版，不再重复整段长文字
    assert fake.detail_text.text != long_msg
    assert len(fake.detail_text.text) < 40
    assert fake.status_label.text != long_msg
    assert len(fake.status_label.text) < 40
    assert fake.logs and fake.logs[-1] == fake.status_label.text


def test_result_hint_enables_word_wrap(qapp):
    """结果区提示标签必须开启自动换行，长引导文案不会被截成一行。"""
    # 直接构造真实主窗口代价高，用源码断言锁定 setWordWrap 接线
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[1] / "src/gui/main_window.py"
    code = p.read_text(encoding="utf-8")
    assert "self.result_hint.setWordWrap(True)" in code, "result_hint 必须开启自动换行"
