# -*- coding: utf-8 -*-
"""哔哩验证态判定回归测试（对齐文库8 Cookie 判定模式）。

用户反馈：点「哔哩验证」弹出官网窗口，页面一加载完就自动消失，顶部显示
「已验证」但实际没验证，无法进行任何操作。根因是旧版用 ``extract_results``
判定成功，而首页同样含 ``book-cell`` 书目卡片，导致首页加载即误报成功。

本测试锁定：
- 首页 / 含书卡的普通页面绝不判定验证成功；
- 只有搜索结果页（非验证码页）或验证 Cookie 命中才算通过；
- 验证框提供「我已完成验证」按钮，且校验严格。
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


# 首页也含书卡：这正是旧版误判的页面特征
HOME_WITH_BOOK_CELLS = (
    '<div class="page-finish"><div class="module"><ol>'
    '<li><a class="book-title-x" href="/novel/1">随便一本书</a></li>'
    '</ol></div></div>'
)
RESULT_PAGE = (
    '<div class="page-finish"><div class="module"><ol>'
    '<li><a class="book-title-x" href="/novel/1">搜索结果书</a></li>'
    '</ol></div></div>'
)
CAPTCHA_PAGE = '<h1>搜索验证</h1><form id="search_challenge">请输入验证码</form>'


class _Cookie:
    """替身 Cookie：name()/value() 返回 bytes，domain() 返回 str。"""

    def __init__(self, name, value, domain=""):
        self._name = str(name).encode("utf-8")
        self._value = str(value).encode("utf-8")
        self._domain = domain

    def name(self):
        return self._name

    def value(self):
        return self._value

    def domain(self):
        return self._domain


# ------------------------------------------------------------------ 纯函数

def test_home_page_never_confirms_verification(qapp):
    """核心回归：首页含书卡但 URL 不是搜索页，绝不能判定验证通过。"""
    from gui.bili_web_search import can_confirm_verify

    assert not can_confirm_verify("https://www.bilinovel.net/", HOME_WITH_BOOK_CELLS)
    assert not can_confirm_verify("https://www.bilinovel.net", HOME_WITH_BOOK_CELLS)


def test_result_page_confirms_verification(qapp):
    """/search.html 的结果页（非验证码页）才算验证通过。"""
    from gui.bili_web_search import can_confirm_verify

    assert can_confirm_verify(
        "https://www.bilinovel.net/search.html?searchkey=%E5%BC%82%E4%B8%96%E7%95%8C",
        RESULT_PAGE)


def test_captcha_page_never_confirms_verification(qapp):
    """验证码页即使 URL 是搜索页，也不能判定通过。"""
    from gui.bili_web_search import can_confirm_verify

    assert not can_confirm_verify(
        "https://www.bilinovel.net/search.html?searchkey=abc", CAPTCHA_PAGE)


def test_cookie_found_confirms_verification(qapp):
    """Cookie 命中是权威标志，任何页面都算通过（与文库8同思路）。"""
    from gui.bili_web_search import can_confirm_verify

    assert can_confirm_verify("https://www.bilinovel.net/", "", cookie_found=True)


def test_verify_cookie_name_is_exact(qapp):
    """Cookie 名用保守精确名单，避免把无关 cookie 误当验证成功。"""
    from gui.bili_web_search import is_verify_cookie_name, is_verify_cookie

    assert is_verify_cookie_name("jieqiSearchVerified_article")
    assert is_verify_cookie_name("jieqiSearchVerified")
    assert not is_verify_cookie_name("cf_clearance")
    assert not is_verify_cookie_name("other_cookie")

    assert is_verify_cookie(_Cookie("jieqiSearchVerified_article", "1", ".bilinovel.net"))
    assert not is_verify_cookie(_Cookie("jieqiSearchVerified_article", "", ".bilinovel.net"))
    assert not is_verify_cookie(_Cookie("cf_clearance", "abc", ".bilinovel.net"))


def test_domain_matches_www_and_bare(qapp):
    """www 与裸域互通，但其他域名不算。"""
    from gui.bili_web_search import domain_matches

    base = "https://www.bilinovel.net"
    assert domain_matches("bilinovel.net", base)
    assert domain_matches(".bilinovel.net", base)
    assert domain_matches("www.bilinovel.net", base)
    assert not domain_matches("evil.com", base)
    assert not domain_matches("", base)


def test_document_cookie_parsing_names(qapp):
    """document.cookie 兜底只认精确名单里的名字。"""
    from gui.bili_web_search import is_verify_cookie_name

    raw = "a=1; jieqiSearchVerified_article=ok; b=2"
    names = [seg.strip().partition("=")[0] for seg in raw.split(";")]
    assert any(is_verify_cookie_name(n) for n in names)


# ------------------------------------------------------------------ 对话框

def test_verify_dialog_has_manual_confirm_button(qapp):
    """验证框提供「我已完成验证」按钮，用户可主动确认而非被动秒关。"""
    from gui.bili_web_search import BiliVerifyDialog

    dlg = BiliVerifyDialog()
    try:
        assert hasattr(dlg, "done_btn")
        assert dlg.done_btn.text() == "我已完成验证"
        # 重试/关闭仍在，白屏时可恢复
        assert dlg.retry_btn.text() == "重试加载"
        assert dlg.close_btn.text() == "关闭"
    finally:
        dlg.close()


def test_verify_dialog_does_not_emit_on_home_html(qapp):
    """首页 HTML（含书卡）加载完不得触发 verified 信号——秒关误报的根因。"""
    from gui.bili_web_search import BiliVerifyDialog

    dlg = BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))
    try:
        # 模拟首页加载完成回调（旧版此处会误判成功并 accept）
        dlg._on_html(HOME_WITH_BOOK_CELLS)
        assert seen == [], "首页加载完成绝不能判定验证成功"
        assert "搜索" in dlg.status.text()
    finally:
        dlg.close()


def test_verify_dialog_manual_confirm_strict(qapp):
    """手动确认也严格：首页不算；Cookie 命中才算。"""
    from gui.bili_web_search import BiliVerifyDialog

    dlg = BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))
    try:
        dlg._check_done("https://www.bilinovel.net/", HOME_WITH_BOOK_CELLS)
        assert seen == [], "首页点确认也不能通过"

        dlg._verify_cookie_found = True
        dlg._check_done("https://www.bilinovel.net/", "")
        assert seen == [1], "Cookie 命中后确认应通过"
    finally:
        dlg.close()
