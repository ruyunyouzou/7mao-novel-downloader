# -*- coding: utf-8 -*-
"""浏览器兜底提速回归测试。

核心：正文还原必须「算法优先、浏览器兜底」——正常章节不得启动浏览器，
避免实测每章 20 秒的无效等待；算法失败时才用浏览器，且浏览器连续失败
要熔断，防止异常章节反复白等。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402


HTML = """<html><body><div id="acontent">
<p>第一段正文内容，足够长用于测试还原逻辑是否被调用到。</p>
<p>第二段正文内容，包含一些中文字符和标点符号，确保提取非空。</p>
</div></body></html>"""


def _params():
    """真实 ShuffleParams：恒等映射，保证算法路径能还原出非空正文。"""
    from gui.bili_core.chapterlog import ShuffleParams
    return ShuffleParams(fixedLength=2, seed=0, a=1, c=0, mod=997)


class _Browser:
    def __init__(self, result=None):
        self.result = result
        self.calls = 0

    def process(self, html, timeout_ms=10000):
        self.calls += 1
        return self.result


def test_algorithm_success_never_starts_browser():
    """算法能还原时，浏览器一次都不能调用——这是提速的关键保证。"""
    from gui.bili_core.source import BiliBookSource
    browser = _Browser(result="<html><body>浏览器结果</body></html>")
    clean = BiliBookSource._restore_page(HTML, _params(), browser)
    assert browser.calls == 0, "算法成功却启动了浏览器，等于每章白等 20 秒"
    assert "第一段正文" in clean and "第二段正文" in clean


def test_browser_used_only_when_algorithm_fails():
    """算法拿不到 params 时，才启用浏览器兜底。"""
    from gui.bili_core.source import BiliBookSource
    browser = _Browser(result="<html><body><div id='acontent'>浏览器还原的正文</div></body></html>")
    clean = BiliBookSource._restore_page(HTML, None, browser)
    assert browser.calls == 1
    assert "浏览器还原的正文" in clean


def test_final_fallback_when_both_fail():
    """算法与浏览器都失败时，仍有兜底正文，不返回空。"""
    from gui.bili_core.source import BiliBookSource
    clean = BiliBookSource._restore_page(HTML, None, _Browser(result=None))
    assert clean, "双失败时必须仍有兜底正文"
    assert "第一段正文" in clean


def test_browser_circuit_breaker_after_consecutive_failures():
    """浏览器连续失败达阈值后熔断，后续 process 直接返回 None 不再等待。"""
    from gui.bili_core.browser import BrowserFallback

    b = BrowserFallback.__new__(BrowserFallback)  # 跳过 __init__ 的 playwright 探测
    b._disabled = False
    b._consecutive_failures = 0
    b._FAIL_THRESHOLD = 2
    once_calls = []

    def fake_once(self, html, timeout_ms=10000):
        once_calls.append(1)
        return None

    b._process_once = fake_once.__get__(b, BrowserFallback)
    assert b.process("x") is None
    assert b.process("x") is None
    assert b._disabled is True
    # 熔断后不再调用真实处理
    before = len(once_calls)
    assert b.process("x") is None
    assert len(once_calls) == before, "熔断后不应再进入浏览器处理"


def test_browser_resets_failure_count_on_success():
    """成功一次应清零失败计数，避免误熔断。"""
    from gui.bili_core.browser import BrowserFallback

    b = BrowserFallback.__new__(BrowserFallback)
    b._disabled = False
    b._consecutive_failures = 0
    b._FAIL_THRESHOLD = 2
    results = [None, "OK"]
    b._process_once = lambda html, timeout_ms=10000: results.pop(0)

    assert b.process("x") is None
    assert b._consecutive_failures == 1
    assert b.process("x") == "OK"
    assert b._consecutive_failures == 0
