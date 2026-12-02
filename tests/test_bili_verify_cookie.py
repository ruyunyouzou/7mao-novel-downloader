# -*- coding: utf-8 -*-
"""哔哩验证态判定回归测试（对齐文库8 Cookie 判定模式）。

用户反馈过两轮误报：
1. 点「哔哩验证」弹出官网窗口，页面一加载完就自动消失、顶部显示「已验证」
   但实际没验证。根因是旧版用 ``extract_results`` 判定，而首页同样含
   ``book-cell`` 书目卡片，导致首页加载即误报成功。
2. 第一次在搜索框输入关键词搜索，进入验证码页就「闪退」；第二次才正常。
   实测站点响应头：验证码页就会下发 ``Set-Cookie:
   jieqiSearchVerified_article=<token>; Max-Age=1800``（只是挑战 token，
   HttpOnly），旧版把它当权威标志 → cookieAdded 首次触发即秒关；第二次
   Cookie 已在共享 profile、不再触发 cookieAdded，窗口才留得住。

本测试锁定：
- 首页 / 含书卡的普通页面绝不判定验证成功；
- **验证码页即使命中验证 Cookie 也绝不判定通过**（Cookie 只是候选信号）；
- 只有非验证码页的搜索结果页 / 详情页 + Cookie 候选（或真人确认）才通过；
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
    """Cookie 只是候选：验证码页 / 首页即使命中也不通过，结果页才算。"""
    from gui.bili_web_search import can_confirm_verify

    search_url = "https://www.bilinovel.net/search.html?searchkey=abc"
    # 站点在验证码页就下发同名 Cookie（实测 Set-Cookie），绝不能放行
    assert not can_confirm_verify(search_url, CAPTCHA_PAGE, cookie_found=True)
    assert not can_confirm_verify("https://www.bilinovel.net/", "", cookie_found=True)
    assert can_confirm_verify(search_url, RESULT_PAGE, cookie_found=True)


def test_detail_page_confirms_verification(qapp):
    """书名唯一命中会 302 跳详情页，能进详情页本身也说明验证已过。"""
    from gui.bili_web_search import can_confirm_verify

    assert can_confirm_verify("https://www.bilinovel.net/novel/3361.html", HOME_WITH_BOOK_CELLS)
    assert not can_confirm_verify("https://www.bilinovel.net/novel/3361.html", CAPTCHA_PAGE)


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
    """手动确认也严格：首页 / 验证码页都不算；结果页 + Cookie 才算。"""
    from gui.bili_web_search import BiliVerifyDialog

    dlg = BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))
    try:
        dlg._check_done("https://www.bilinovel.net/", HOME_WITH_BOOK_CELLS)
        assert seen == [], "首页点确认也不能通过"

        dlg._verify_cookie_found = True
        dlg._check_done("https://www.bilinovel.net/", "")
        assert seen == [], "首页即使 Cookie 命中也不能通过"

        search_url = "https://www.bilinovel.net/search.html?searchkey=abc"
        dlg._check_done(search_url, CAPTCHA_PAGE)
        assert seen == [], "验证码页即使 Cookie 命中也不能通过"

        dlg._check_done(search_url, RESULT_PAGE)
        assert seen == [1], "结果页 + Cookie 候选确认应通过"
    finally:
        dlg.close()


def test_first_search_captcha_cookie_does_not_close(qapp, monkeypatch):
    """实测回归：第一次搜索时验证码页下发同名 Cookie，窗口绝不能秒关。

    这正是用户报的「第一次搜索进入验证页面就闪退、第二次才正常」。
    """
    from gui import bili_web_search as mod

    dlg = mod.BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))

    class _ImmediateTimer:
        @staticmethod
        def singleShot(ms, cb):
            cb()

    monkeypatch.setattr(mod, "QTimer", _ImmediateTimer)
    try:
        # 模拟验证码页加载完成（页面快照）
        dlg._on_html(CAPTCHA_PAGE)
        # 模拟站点响应头 Set-Cookie 写入（真实值形如 32 位 token）
        dlg._on_cookie_added(_Cookie(
            "jieqiSearchVerified_article",
            "3d2b90ab8cb73947f8b26fa2d01293f3dc6c61158ab498d01b145aff8ff7e836",
            ".bilinovel.net"))
        assert seen == [], "验证码页的 Cookie 绝不能判定验证通过并关闭窗口"
        assert not dlg._auto_finish_scheduled
        assert dlg._verify_cookie_found, "Cookie 应记为候选，供结果页阶段放行"
        assert "验证码" in dlg.status.text()
    finally:
        dlg.close()


def test_cookie_then_result_page_auto_finishes(qapp, monkeypatch):
    """真人过完验证码跳到结果页后，Cookie 候选应自动完成验证（无需多点一次）。"""
    from gui import bili_web_search as mod

    dlg = mod.BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))

    class _ImmediateTimer:
        @staticmethod
        def singleShot(ms, cb):
            cb()

    monkeypatch.setattr(mod, "QTimer", _ImmediateTimer)
    try:
        dlg._on_cookie_added(_Cookie(
            "jieqiSearchVerified_article", "challenge-token", ".bilinovel.net"))
        assert seen == [], "验证码页阶段仍应保持窗口"

        # 模拟 loadFinished → toHtml 拿到结果页
        dlg._on_html(RESULT_PAGE)
        dlg._last_url = "https://www.bilinovel.net/search.html?searchkey=abc"
        dlg._try_auto_finish()
        assert seen == [1], "结果页 + Cookie 候选应自动完成验证"
        assert dlg._auto_finish_scheduled
    finally:
        dlg.close()


def test_dialog_primes_existing_cookies_on_open(qapp, monkeypatch):
    """第二次打开验证框：构造阶段必须主动载入 profile 里已有的 HttpOnly Cookie。

    否则 cookieAdded 不再触发、document.cookie 又读不到 HttpOnly，过完验证码
    也不会自动关窗，只能手动点「我已完成验证」（体验回退）。
    """
    from gui import bili_web_search as mod

    calls = []
    monkeypatch.setattr(mod.BiliVerifyDialog, "_prime_existing_cookies",
                        lambda self: calls.append(1))
    dlg = mod.BiliVerifyDialog()
    try:
        assert calls == [1], "打开验证框时应主动载入已有 Cookie"
    finally:
        dlg.close()


def test_primed_existing_cookie_auto_finishes_after_result(qapp, monkeypatch):
    """已有 Cookie（cookieAdded 不再触发）时，过完验证码仍能自动关窗。"""
    from gui import bili_web_search as mod

    dlg = mod.BiliVerifyDialog()
    seen = []
    dlg.verified.connect(lambda: seen.append(1))

    class _ImmediateTimer:
        @staticmethod
        def singleShot(ms, cb):
            cb()

    # 构造后再替换 QTimer，避免影响 __init__ 里的看门狗构造
    monkeypatch.setattr(mod, "QTimer", _ImmediateTimer)
    existing = _Cookie("jieqiSearchVerified_article", "already-there",
                       ".bilinovel.net")

    class _Store:
        @staticmethod
        def loadAllCookies():
            # Qt 行为：loadAllCookies() 为每个已有 Cookie 重新触发 cookieAdded
            dlg._on_cookie_added(existing)

    try:
        dlg.cookie_store = _Store()
        dlg._prime_existing_cookies()
        assert dlg._verify_cookie_found, "已有 Cookie 应记为候选"
        assert seen == [], "载入阶段（当前仍是首页）绝不能关窗"
        # 模拟 loadFinished → toHtml 拿到结果页；离屏环境页面未真正导航，
        # 需显式设置 URL 快照（真实运行时 webpage.url() 就是结果页 URL）
        dlg._on_html(RESULT_PAGE)
        dlg._last_url = "https://www.bilinovel.net/search.html?searchkey=abc"
        dlg._try_auto_finish()
        assert seen == [1], "结果页 + 已有 Cookie 应自动完成验证"
    finally:
        dlg.close()
