# -*- coding: utf-8 -*-
"""哔哩轻小说「软件内搜索 + 验证」，对齐文库8的内嵌模式。

站点对搜索加了真人图片验证码（通过后 30 分钟免验证）。参考文库8的做法：

1. ``BiliVerifyDialog`` —— 可见的内嵌浏览器「验证」对话框（对标文库8官网登录）：
   用户在软件里搜索任意关键词，手动过一次验证码。判定验证成功的**权威标志是
   站点写入的验证 Cookie**（与文库8用 jieqiUserInfo 判登录同思路），而不是页面
   里有没有书目卡片——首页同样有书卡，旧版据此判定导致「首页一加载就秒关并
   误报已验证」。若 Cookie 名变化，用户也可在看到搜索结果后主动点
   「我已完成验证」，此时严格校验当前页是搜索结果页且非验证码页才放行。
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

    两种情形之一才算数：
      1. 站点写入了验证 Cookie（``cookie_found``）；
      2. 真人确实在搜索页（``/search.html``）看到了结果页，且不是验证码页。

    首页（``https://www.bilinovel.net/``）URL 不含 ``/search.html``，因此
    「首页加载完成」绝不会被误判为验证通过——这正是旧版秒关误报的根因。
    """
    if cookie_found:
        return True
    if not bili_core.is_search_page(url):
        return False
    text = html or ""
    return bili_core.is_result_page(text) and not bili_core.is_captcha_page(text)


class BiliVerifyDialog(QDialog):
    """软件内嵌浏览器人工验证（对齐文库8官网登录的 Cookie 判定模式）。

    关键修正：绝不把「首页加载完成 / 页面里有书卡」当作验证成功。旧版用
    ``extract_results`` 判定，而首页同样含 ``book-cell``，导致窗口秒关、
    顶部误报「已验证」、验证码其实没过。现在只有两条确认路径：

    1. Cookie 命中（``cookieAdded`` / ``document.cookie`` 兜底）→ 自动完成；
    2. 真人在搜索页完成验证码、看到结果后主动点「我已完成验证」→ 严格校验
       当前页是搜索结果页且非验证码页，才放行。
    """

    verified = Signal()  # 验证成功（Cookie 命中，或真人确认且校验通过）

    def __init__(self, base: str = "", parent=None) -> None:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        super().__init__(parent)
        self.base = str(base or _BASE).rstrip("/")
        self._done = False
        self._verify_cookie_found = False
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
    def _on_cookie_added(self, cookie) -> None:
        if self._done or not is_verify_cookie(cookie):
            return
        if not domain_matches(cookie_domain(cookie), self.base):
            return
        self._verify_cookie_found = True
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
        # profile 已有 Cookie 时 cookieAdded 不再触发，主动读 document.cookie 兜底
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
                self.status.setText("已识别到验证通过，正在关闭…")
                QTimer.singleShot(600, self._finish)
                return

    def _on_html(self, html: str) -> None:
        """只更新提示文案，绝不在此判定验证成功。"""
        if self._done:
            return
        if bili_core.is_captcha_page(html or ""):
            self.status.setText("请在页面中输入图片验证码完成验证。")
        elif bili_core.is_search_page(self.webpage.url().toString()):
            self.status.setText("已在搜索页。若已通过验证码看到结果，请点「我已完成验证」。")
        else:
            self.status.setText(
                "请在浏览器中搜索任意关键词并完成图片验证码，然后点「我已完成验证」。")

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
