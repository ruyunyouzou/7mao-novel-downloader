# -*- coding: utf-8 -*-
"""文库8「浏览器搜索」兜底通道。

参考 mikufoxxx/Wenku8_Flutter：在线书源的搜索页在真实 WebView 里打开，
由浏览器完成 Cloudflare 质询并携带登录 Cookie，再把页面结果解析成书目。

普通通道拿不到 `.net` 的搜索结果时（403 / <h1>Welcome</h1> 占位页），
改用本模块在软件内嵌 Chromium 中执行同源 fetch，按 GBK 解码后返回 HTML，
交给 wenku8_search._extract_books() 复用同一套解析与模糊匹配逻辑。
2026-11-28 诊断后已移除 charset=gbk，并把不带 charset 的 GET 搜索提为第一通道。
"""

from __future__ import annotations

import json
from typing import List
from urllib.parse import quote

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Qt

from .wenku8_core.wenku8_auth import get_base_url, get_cookie
from .wenku8_core.wenku8_match import matches as _matches, relevance as _relevance
from .wenku8_core.wenku8_search import _extract_books
from .wenku8_core.wenku8_web_context import (
    get_shared_profile, inject_cookies as _inject_cookies_into_profile,
)

# 与参考 App 发行包一致的桌面浏览器指纹（Cloudflare 放行 WebView 时使用）
_WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0"
)


def build_search_url(base: str, keyword: str, page: int = 1) -> str:
    """构造 GBK 查询地址；**不要带 charset=gbk**（会触发 Cloudflare 403）。"""
    kw = quote(str(keyword or "").strip().encode("gbk"))
    url = (f"{base.rstrip('/')}/modules/article/search.php"
           f"?searchtype=articlename&searchkey={kw}")
    if page > 1:
        url += f"&page={page}"
    return url


def build_search_post_body(keyword: str, page: int = 1, enc: str = "gbk") -> str:
    """构造 POST /so.php 兜底请求体（GBK 百分号编码，不含 charset 参数）。"""
    raw = str(keyword or "").strip()
    kw = quote(raw.encode(enc))
    submit = quote("轻小说搜索".encode(enc))
    body = f"searchtype=articlename&searchkey={kw}&Submit={submit}"
    if page > 1:
        body += f"&page={page}"
    return body


def parse_search_html(html: str, keyword: str, base: str) -> List[dict]:
    """把搜索页 HTML 解析为命中书目（含相关性排序）。

    补齐与 UI 同构的字段（words_num/tags/score），避免结果表格硬取键崩溃。
    """
    books = _extract_books(html or "", base)
    hits = [b for b in books if _matches(keyword, b.get("title", ""))]
    # 用 _rel 排序后移除，对外返回干净结构（与其他搜索通道一致）
    for b in hits:
        b["_rel"] = _relevance(keyword, b.get("title", ""))
    hits.sort(key=lambda b: b["_rel"], reverse=True)
    for b in hits:
        b.pop("_rel", None)
        b.setdefault("words_num", "")
        b.setdefault("tags", "")
        b.setdefault("score", "")
    return hits


class Wenku8WebSearch(QObject):
    """在 GUI 线程的 WebEngine 中完成一次文库8搜索。

    用法：创建对象 → 连接 finished/failed → start()。对象需由调用方保持引用，
    完成后自动 deleteLater()。
    """

    finished = Signal(list)
    failed = Signal(str)

    def __init__(self, keyword: str, page: int = 1, base: str = "", parent=None) -> None:
        super().__init__(parent)
        from PySide6.QtWebEngineCore import QWebEnginePage
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self.keyword = str(keyword or "").strip()
        self.page_no = max(1, int(page or 1))
        self.base = (base or get_base_url()).rstrip("/")
        self._done = False

        # 隐藏的浏览器窗口：必须有 QWebEngineView 才能正常执行 JS / Cookie 质询。
        # 健壮性：无 parent 的 QWebEngineView 是顶级窗口，某些 Qt/Windows 组合下
        # setVisible(False) 前可能以系统标题栏闪一帧。这里显式声明为无框工具窗
        # + 不上屏属性，双保险确保它永不出现在屏幕（与启动白框主因无关，主因是
        # changelog/stats 动态卡片的孤立顶层控件）。
        self.view = QWebEngineView()
        self.view.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnBottomHint)
        self.view.setAttribute(Qt.WA_DontShowOnScreen, True)
        self.view.resize(1, 1)
        self.view.setVisible(False)
        # 复用共享持久化 profile：官网登录与搜索在同一浏览器上下文，
        # Cloudflare clearance 不再跨独立 profile 注入而失效。
        self.profile = get_shared_profile()
        self.store = self.profile.cookieStore()
        self.webpage = QWebEnginePage(self.profile, self.view)
        self.view.setPage(self.webpage)

        self._inject_cookies()
        self.webpage.loadFinished.connect(self._on_home_loaded)
        self.view.setUrl(QUrl(self.base + "/index.php"))
        # 兜底超时：WebEngine 在某些网络下不回调 loadFinished
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        # 挑刺 #44：WebEngine 是兜底通道（主通道 httpcloak 已能过盾），
        # 30 秒看门狗过长，失败时会长时间拖住界面；收紧到 15 秒。
        self._timer.timeout.connect(lambda: self._fail("浏览器搜索超时"))
        self._timer.start(15000)

    def _inject_cookies(self) -> None:
        """把软件保存的登录 Cookie 注入共享 Profile。

        官网浏览器登录的 Cookie 本就留在共享会话里（无需注入）；这里主要
        兼容「粘贴 Cookie / 账号密码」方式登录、会话里尚无登录态的场景。
        共享 profile 注入是幂等的，不会破坏已有的 Cloudflare clearance。
        """
        try:
            _inject_cookies_into_profile(self.base, get_cookie())
        except Exception:  # noqa: BLE001
            pass

    def _finish(self, result: List[dict] | None = None, err: str = "") -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        poll = getattr(self, "_poll", None)
        if poll is not None:
            poll.stop()
        try:
            self.webpage.loadFinished.disconnect(self._on_home_loaded)
        except Exception:  # noqa: BLE001
            pass
        if err:
            self.failed.emit(err)
        else:
            self.finished.emit(result or [])
        self.deleteLater()

    def _fail(self, msg: str) -> None:
        self._finish(err=msg)

    def _on_home_loaded(self, ok: bool) -> None:
        # 首次加载首页：建立 Cloudflare clearance；随后同源 fetch 搜索接口
        url = build_search_url(self.base, self.keyword, self.page_no)
        body = build_search_post_body(self.keyword, self.page_no)
        # Qt 的 runJavaScript 不会等待 Promise：把结果写入页面全局变量再轮询。
        # 先按官网表单 POST /so.php（真实浏览器通道），失败/占位页再退回 GET。
        js = (
            "window.__wk8result='PENDING';"
            "(async function(){"
            f"const u={json.dumps(url)};"
            # 挑刺 #45：POST 兜底用基于 base 的完整路径，兼容带子路径的部署。
            f"const postUrl={json.dumps(self.base.rstrip('/') + '/so.php')};"
            f"const body={json.dumps(body)};"
            "const sleep=ms=>new Promise(r=>setTimeout(r,ms));"
            "async function grab(u,opt){"
            "const r=await fetch(u,opt);const b=await r.arrayBuffer();"
            "return new TextDecoder('gbk').decode(b);}"
            "function blocked(s){"
            "if(!s)return true;"
            "const low=s.toLowerCase();"
            "return s.indexOf('<h1>Welcome</h1>')>=0"
            "||low.indexOf('attention required')>=0"
            "||low.indexOf('just a moment')>=0"
            "||low.indexOf('cf-error')>=0;}"
            "const postOpt={method:'POST',body:body,credentials:'include',"
            "headers:{'Content-Type':'application/x-www-form-urlencoded'}};"
            "let t='';"
            # 诊断结论：带 charset 的 POST 会被拦；不带 charset 的 GET 已实测可用，
            # 所以 GET 优先，POST 仅作为最后的浏览器表单兜底。
            "try{t=await grab(u,{credentials:'include'});}catch(e){}"
            "if(blocked(t)){await sleep(1500);"
            "try{t=await grab(u,{credentials:'include'});}catch(e){}}"
            "if(blocked(t)){"
            "try{t=await grab(postUrl,postOpt);}catch(e){}}"
            "window.__wk8result=(t&&!blocked(t))?t:'ERR:empty';})();"
        )
        try:
            self.webpage.runJavaScript(js)
            self._poll_count = 0
            self._poll = QTimer(self)
            self._poll.setInterval(300)
            self._poll.timeout.connect(self._poll_result)
            self._poll.start()
        except Exception as exc:  # noqa: BLE001
            self._fail(f"浏览器搜索执行失败：{exc}")

    def _poll_result(self) -> None:
        self._poll_count = getattr(self, "_poll_count", 0) + 1
        if self._poll_count > 40:  # 挑刺 #44：12 秒（配合 15 秒看门狗）
            self._poll.stop()
            self._fail("浏览器搜索响应超时")
            return
        self.webpage.runJavaScript("window.__wk8result || ''", self._on_search_html)

    def _on_search_html(self, html: str) -> None:
        if self._done:
            return
        if html in ("", "PENDING"):
            return  # 异步 fetch 尚未完成，继续轮询
        poll = getattr(self, "_poll", None)
        if poll is not None:
            poll.stop()
        if not isinstance(html, str) or html.startswith("ERR:"):
            self._fail("浏览器搜索未返回页面内容")
            return
        if "<h1>Welcome</h1>" in html:
            self._fail("站点搜索接口返回占位页")
            return
        try:
            result = parse_search_html(html, self.keyword, self.base)
        except Exception as exc:  # noqa: BLE001
            self._fail(f"搜索结果解析失败：{exc}")
            return
        self._finish(result)
