# -*- coding: utf-8 -*-
"""哔哩轻小说「软件内搜索 + 验证」，对齐文库8的内嵌模式。

站点对搜索加了真人图片验证码（通过后 30 分钟免验证）。参考文库8的做法：

1. ``BiliVerifyDialog`` —— 可见的内嵌浏览器「验证」对话框（对标文库8官网登录）：
   用户在软件里搜索任意关键词，手动过一次验证码。判定成功要同时看**页面状态**
   和 Cookie：站点在「搜索验证」页就会下发 ``jieqiSearchVerified_article``
   （只是挑战 token，实测响应头 Set-Cookie + Max-Age=1800），所以 Cookie 命中
   只是候选信号，必须等页面离开验证码页、来到搜索结果页 / 详情页才放行。
   旧版把 Cookie 当权威标志，导致第一次搜索窗口秒关（用户报「闪退」）、
   第二次因 Cookie 已存在、cookieAdded 不再触发才看着「正常」。
   首页同样有书卡，也绝不能据此判定；用户可主动点「我已完成验证」，
   此时同样严格校验当前页非验证码页且是搜索结果页 / 详情页。
2. ``BiliWebSearch`` —— 后台隐藏浏览器搜索（对标 Wenku8WebSearch）：
   复用同一共享 profile 的验证态，直接 load 搜索页并读取 HTML，解析结果回填；
   若页面仍是验证码页（验证过期），发 ``need_captcha`` 让用户重新验证。

两者共用进程级持久化 profile，验证码只在过期时才需要用户介入一次。
"""

from __future__ import annotations

from PySide6.QtCore import QObject, QTimer, QUrl, Signal, Qt
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
)

from . import bili_core

_BASE = "https://www.bilinovel.net"

# 进程级共享 profile（模块持有，避免随对话框销毁导致验证 cookie 丢失）
_BILI_PROFILE = None


def _shared_bili_profile():
    global _BILI_PROFILE
    from PySide6.QtWebEngineCore import QWebEngineProfile
    if _BILI_PROFILE is None:
        _BILI_PROFILE = QWebEngineProfile("bili-shared")
        _BILI_PROFILE.setHttpUserAgent(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    return _BILI_PROFILE


def _new_page(parent):
    """在共享 profile 上创建 QWebEnginePage，避免默认私有 profile 不共享验证态。"""
    from PySide6.QtWebEngineCore import QWebEnginePage
    return QWebEnginePage(_shared_bili_profile(), parent)


class BiliWebSearch(QObject):
    """后台隐藏浏览器搜索：复用验证态，load 搜索页后解析结果。

    用法：创建对象 → 连接 ``finished(list)`` / ``need_captcha()`` / ``failed(str)``
    → ``start()``。对象由调用方保持引用，结束后自动 deleteLater()。
    """

    finished = Signal(list)     # 书目列表
    need_captcha = Signal()     # 需要用户重新验证
    failed = Signal(str)

    def __init__(self, keyword: str, page: int = 1, base: str = "",
                 search_type: str = "", parent=None) -> None:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        super().__init__(parent)
        self.keyword = str(keyword or "").strip()
        self.page_no = max(1, int(page or 1))
        self.base = str(base or _BASE).rstrip("/")
        mode = str(search_type or "").strip()
        # tab=1 → 搜作者；tab=0 → 搜书名（站点 book）。传给站点服务端过滤。
        self.search_type = "author" if mode == "1" else "book"
        self._done = False

        # 隐藏浏览器：必须有 QWebEngineView 才能正常加载页面与脚本
        self.view = QWebEngineView()
        self.view.setWindowFlags(
            self.view.windowFlags() | Qt.Tool | Qt.FramelessWindowHint)
        self.view.setAttribute(Qt.WA_DontShowOnScreen, True)
        self.view.resize(1, 1)
        self.view.setVisible(False)
        self.webpage = _new_page(self.view)
        self.view.setPage(self.webpage)
        self.webpage.loadFinished.connect(self._on_loaded)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self._fail("搜索超时"))

    def start(self) -> None:
        url = bili_core.build_search_url(
            self.base, self.keyword, self.page_no, search_type=self.search_type)
        self._timer.start(20000)
        self.webpage.setUrl(QUrl(url))

    def _finish(self) -> None:
        if self._done:
            return
        self._done = True
        self._timer.stop()
        try:
            self.webpage.loadFinished.disconnect(self._on_loaded)
        except Exception:  # noqa: BLE001
            pass
        self.deleteLater()

    def _fail(self, msg: str) -> None:
        if self._done:
            return
        self._finish()
        self.failed.emit(msg)

    def _on_loaded(self, ok: bool) -> None:
        if self._done:
            return
        if not ok:
            self._fail("页面加载失败")
            return
        self.webpage.toHtml(self._on_html)

    def _on_html(self, html: str) -> None:
        if self._done:
            return
        if not html:
            self._fail("未获取到页面内容")
            return
        if bili_core.is_captcha_page(html):
            self._finish()
            self.need_captcha.emit()
            return
        results = bili_core.extract_results(html, self.webpage.url().toString())
        if not results:
            self._fail("未识别到搜索结果（站点可能改版或无匹配）")
            return
        self._finish()
        self.finished.emit(results)


# ---------------------------------------------------------------------------
# 验证态判定（纯函数，可离线单测；与文库8 wenku8_browser_login 同构）
# ---------------------------------------------------------------------------

# Jieqi CMS 搜索验证 Cookie：真人通过验证码后写入，未验证时不存在。
# 采用保守的精确名单，避免把站点其他 cookie 误当验证成功。
_VERIFY_COOKIE_NAMES = (
    "jieqisearchverified_article",
    "jieqisearchverified",
    "searchverified",
    "search_verified",
)


def _qbytearray_to_str(raw) -> str:
    try:
        if isinstance(raw, str):
            return raw
        return bytes(raw).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""


def cookie_name(cookie) -> str:
    try:
        return _qbytearray_to_str(cookie.name())
    except Exception:  # noqa: BLE001
        return ""


def cookie_value(cookie) -> str:
    try:
        return _qbytearray_to_str(cookie.value())
    except Exception:  # noqa: BLE001
        return ""


def cookie_domain(cookie) -> str:
    try:
        return str(cookie.domain() or "").lstrip(".").lower()
    except Exception:  # noqa: BLE001
        return ""


def host_of(base: str) -> str:
    return str(base or "").split("//", 1)[-1].split("/", 1)[0].lower()


def domain_matches(cookie_domain_str: str, base: str) -> bool:
    d = str(cookie_domain_str or "").lstrip(".").lower()
    host = host_of(base)
    if not d or not host:
        return False
    return d == host or host.endswith("." + d) or d.endswith("." + host)


def is_verify_cookie_name(name: str) -> bool:
    return str(name or "").strip().lower() in _VERIFY_COOKIE_NAMES


def is_verify_cookie(cookie) -> bool:
    """是否是搜索验证通过的 Cookie（精确名单 + 非空值）。"""
    return is_verify_cookie_name(cookie_name(cookie)) and bool(cookie_value(cookie).strip())


def can_confirm_verify(url: str, html: str, cookie_found: bool = False) -> bool:
    """能否确认验证通过。

    **实测纠正**：站点在「搜索验证」页（图片验证码页）的响应头里就会写
    ``Set-Cookie: jieqiSearchVerified_article=<32位token>; Max-Age=1800``，
    那个值只是「挑战 token」，**不代表真人已通过验证码**。旧版把 Cookie 命中
    当成权威标志、任何页面都放行，于是第一次搜索时 cookieAdded 首次触发就
    把验证窗口自动关掉（用户看到「闪退」）；第二次因为 Cookie 已在共享
    profile 里、cookieAdded 不再触发，窗口才留得住，看起来「第二次才正常」。

    因此 Cookie 只是**候选信号**，必须同时满足：
      1. 当前页面不是验证码页；
      2. 当前 URL 是搜索页或详情页（首页不算——首页也含书卡）；
      3. 页面是结果页 / 详情页，或已收到验证 Cookie。
    """
    text = html or ""
    # 验证码页一律不放行，哪怕 Cookie 已命中（那个 Cookie 只是挑战 token）
    if bili_core.is_captcha_page(text):
        return False
    on_search = bili_core.is_search_page(url)
    on_detail = bili_core.is_detail_page_url(url)
    if not (on_search or on_detail):
        return False
    if cookie_found:
        return True
    # 没拿到 Cookie 时，仍允许真人在结果页 / 详情页主动确认
    return on_detail or bili_core.is_result_page(text)


class BiliVerifyDialog(QDialog):
    """软件内嵌浏览器人工验证（对齐文库8官网登录的 Cookie 判定模式）。

    关键修正：绝不把「首页加载完成 / 页面里有书卡 / 收到验证 Cookie」单独
    当作验证成功。旧版用 ``extract_results`` 判定（首页含 ``book-cell``）导致
    窗口秒关；后来改成 Cookie 权威判定，又被站点在验证码页下发的同名 Cookie
    骗到——第一次搜索窗口秒关（用户报「闪退」），第二次才正常。

    现在 Cookie 只记为候选，两条确认路径都要过页面状态门控：

    1. Cookie 候选 + 当前页非验证码页且是搜索结果页 / 详情页 → 自动完成；
    2. 真人点「我已完成验证」→ 同样严格校验页面后才放行。
    """

    verified = Signal()  # 验证成功（Cookie 命中，或真人确认且校验通过）

    def __init__(self, base: str = "", parent=None) -> None:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        super().__init__(parent)
        self.base = str(base or _BASE).rstrip("/")
        self._done = False
        self._verify_cookie_found = False
        # 最近一次页面快照：Cookie 只是候选信号，必须配合页面状态判定，
        # 否则站点在验证码页下发的同名 Cookie 会把窗口秒关（用户报「闪退」）。
        self._last_url = ""
        self._last_html = ""
        self._auto_finish_scheduled = False
        self.setWindowTitle("哔哩轻小说验证")
        self.setMinimumSize(940, 680)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        hint = QLabel(
            "请在下方浏览器中搜索任意关键词，并手动完成图片验证码。"
            "看到搜索结果后点「我已完成验证」（若站点写入验证 Cookie 会自动关闭）。"
            "通过后 30 分钟内搜索无需再次验证。")
        hint.setWordWrap(True)
        root.addWidget(hint)

        bar = QHBoxLayout()
        self.search_edit = QLineEdit("", self)
        self.search_edit.setPlaceholderText("输入书名 / 作者 / 标签")
        self.search_btn = QPushButton("搜索", self)
        self.retry_btn = QPushButton("重试加载", self)
        self.done_btn = QPushButton("我已完成验证", self)
        self.close_btn = QPushButton("关闭", self)
        bar.addWidget(self.search_edit)
        bar.addWidget(self.search_btn)
        bar.addWidget(self.retry_btn)
        bar.addStretch(1)
        bar.addWidget(self.done_btn)
        bar.addWidget(self.close_btn)
        root.addLayout(bar)

        self.view = QWebEngineView(self)
        self.webpage = _new_page(self.view)
        self.view.setPage(self.webpage)
        root.addWidget(self.view, 1)

        self.status = QLabel("请在浏览器中搜索关键词并完成图片验证码", self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self.search_btn.clicked.connect(self._do_search)
        self.search_edit.returnPressed.connect(self._do_search)
        self.close_btn.clicked.connect(self.close)
        self.retry_btn.clicked.connect(self._retry)
        self.done_btn.clicked.connect(self._on_done_clicked)
        self.webpage.loadFinished.connect(self._on_loaded)

        # 共享 profile 的 Cookie 监听：站点验证通过后写入 Cookie（文库8同款判定）
        self.cookie_store = _shared_bili_profile().cookieStore()
        self.cookie_store.cookieAdded.connect(self._on_cookie_added)
        # 第二次及以后打开验证框时，Cookie 已在 profile 里、cookieAdded 不会再
        # 触发，且它是 HttpOnly（document.cookie 读不到）。主动载入一次，让已有
        # Cookie 重新走同一套门控，保证过完验证码仍能自动关窗而不用多点一下。
        self._prime_existing_cookies()

        # 加载超时看门狗：WebEngine 在某些环境会因 GPU / 网络问题既不触发
        # loadFinished 也不显示错误，页面白屏且无提示（用户「等几小时没反应」）。
        self._load_timer = QTimer(self)
        self._load_timer.setSingleShot(True)
        self._load_timer.timeout.connect(self._on_load_timeout)

        # 打开首页仅作入口：绝不在首页加载完成时判定验证成功
        self._load_url = self.base + "/"
        self.view.setUrl(QUrl(self._load_url))
        self._load_timer.start(30000)

    # ---- Cookie 判定 ----
    def _prime_existing_cookies(self) -> None:
        """主动载入共享 profile 里已有的 Cookie，补齐「第二次打开」场景。

        ``cookieAdded`` 只在 Cookie 新增时触发；站点验证 Cookie 带 ``HttpOnly``，
        ``document.cookie`` 也读不到。若不主动载入，第二次打开验证框时即使真人
        过完验证码、页面跳到结果页，``_verify_cookie_found`` 仍是 False，自动
        关窗失效（只能手动点「我已完成验证」）。``loadAllCookies()`` 会为每个
        已有 Cookie 重新触发一次 ``cookieAdded``，直接复用同一套页面门控即可。
        """
        try:
            loader = (getattr(self.cookie_store, "loadAllCookies", None)
                      or getattr(self.cookie_store, "getAllCookies", None))
            if loader:
                loader()
        except Exception:  # noqa: BLE001
            pass

    def _on_cookie_added(self, cookie) -> None:
        if self._done or not is_verify_cookie(cookie):
            return
        if not domain_matches(cookie_domain(cookie), self.base):
            return
        # 站点在验证码页就会下发这个 Cookie（实测 Set-Cookie:
        # jieqiSearchVerified_article=<token>; Max-Age=1800），它只是挑战 token。
        # 绝不能据此关闭窗口——只记为候选，等页面真正离开验证码页再放行。
        self._verify_cookie_found = True
        self._try_auto_finish()

    def _try_auto_finish(self) -> None:
        """Cookie 命中后，只有当前页面确实不再是验证码页才自动关闭。

        这样第一次搜索（Cookie 首次写入）不会秒关；真人完成验证码、页面
        跳到结果页后，``_on_html`` 会再次调用这里，此时才自动完成。
        """
        if self._done or self._auto_finish_scheduled or not self._verify_cookie_found:
            return
        if not can_confirm_verify(self._last_url, self._last_html, True):
            self.status.setText(
                "已收到站点下发的验证凭证，但它还不足以确认通过；"
                "请完成图片验证码、看到搜索结果后点「我已完成验证」。")
            return
        self._auto_finish_scheduled = True
        self.status.setText("已识别到验证通过，正在关闭…")
        QTimer.singleShot(600, self._finish)

    def _on_loaded(self, ok: bool) -> None:
        if self._done:
            return
        self._load_timer.stop()
        if not ok:
            self.status.setText(
                "页面加载失败。请点「重试加载」并检查网络；"
                "若你已在浏览器中完成验证，也可点「我已完成验证」。")
            return
        # 非 HttpOnly Cookie 的补充兜底；HttpOnly 验证 Cookie 由
        # _prime_existing_cookies() 从 cookieStore 载入（document.cookie 读不到）
        try:
            self.webpage.runJavaScript("document.cookie || ''", self._on_document_cookie)
        except Exception:  # noqa: BLE001
            pass
        self.webpage.toHtml(self._on_html)

    def _on_document_cookie(self, raw: str) -> None:
        if self._done or not isinstance(raw, str) or not raw:
            return
        for seg in raw.split(";"):
            key, sep, val = seg.strip().partition("=")
            if sep and is_verify_cookie_name(key) and val.strip():
                self._verify_cookie_found = True
                self._try_auto_finish()
                return

    def _on_html(self, html: str) -> None:
        """更新提示文案与页面快照；Cookie 命中时尝试自动完成（需非验证码页）。"""
        if self._done:
            return
        text = html or ""
        self._last_html = text
        try:
            self._last_url = self.webpage.url().toString()
        except Exception:  # noqa: BLE001
            self._last_url = ""
        if bili_core.is_captcha_page(text):
            self.status.setText("请在页面中输入图片验证码完成验证。")
        elif bili_core.is_search_page(self._last_url):
            self.status.setText("已在搜索页。若已通过验证码看到结果，请点「我已完成验证」。")
        else:
            self.status.setText(
                "请在浏览器中搜索任意关键词并完成图片验证码，然后点「我已完成验证」。")
        # 验证码页加载完时若 Cookie 早已写入，这里仍然拦住；用户过完验证码
        # 跳到结果页后，下一次 loadFinished 会走到这里并自动放行。
        self._try_auto_finish()

    def _on_done_clicked(self) -> None:
        """真人主动确认：必须校验确实通过验证，绝不无条件标记成功。"""
        if self._done:
            return
        url = self.webpage.url().toString()
        self.webpage.toHtml(lambda html: self._check_done(url, html))

    def _check_done(self, url: str, html: str) -> None:
        if self._done:
            return
        if can_confirm_verify(url, html, self._verify_cookie_found):
            self.status.setText("验证成功，正在关闭…")
            self._finish()
        else:
            self.status.setText(
                "尚未检测到验证通过：请先在浏览器中搜索关键词并完成图片验证码，"
                "确认看到搜索结果后再点「我已完成验证」。")

    def _finish(self) -> None:
        if self._done:
            return
        self._done = True
        self._load_timer.stop()
        self.verified.emit()
        self.accept()

    def _do_search(self) -> None:
        kw = self.search_edit.text().strip()
        if not kw:
            self.status.setText("请输入关键词")
            return
        self.status.setText(f"正在搜索「{kw}」… 若出现验证码请输入")
        self._load_url = bili_core.build_search_url(self.base, kw, 1)
        self.view.setUrl(QUrl(self._load_url))
        self._load_timer.start(30000)

    def _retry(self) -> None:
        """重新加载当前页面（白屏 / 加载失败后的手动恢复入口）。"""
        if self._done:
            return
        self.status.setText("正在重新加载…")
        self.view.setUrl(QUrl(self._load_url))
        self._load_timer.start(30000)

    def _on_load_timeout(self) -> None:
        """加载超时：给可见提示，让用户重试或检查网络，不再静默白屏。"""
        if self._done:
            return
        self.status.setText(
            "页面加载超时（30 秒）。请检查网络后点「重试加载」；"
            "若反复白屏，可确认 www.bilinovel.net 是否可访问。完成后点「我已完成验证」。")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._done = True
        if getattr(self, "_load_timer", None) is not None:
            self._load_timer.stop()
        try:
            self.cookie_store.cookieAdded.disconnect(self._on_cookie_added)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.webpage.loadFinished.disconnect(self._on_loaded)
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)
