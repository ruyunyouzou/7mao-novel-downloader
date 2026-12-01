# -*- coding: utf-8 -*-
"""哔哩轻小说「软件内搜索 + 验证」，对齐文库8的内嵌模式。

站点对搜索加了真人图片验证码（通过后 30 分钟免验证）。参考文库8的做法：

1. ``BiliVerifyDialog`` —— 可见的内嵌浏览器「验证」对话框（对标文库8官网登录）：
   用户在软件里打开哔哩搜索页，手动过一次验证码；检测到结果页即视为验证成功，
   验证态（jieqiSearchVerified_article / cf_clearance）留在共享 profile 里。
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

    def __init__(self, keyword: str, page: int = 1, base: str = "", parent=None) -> None:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        super().__init__(parent)
        self.keyword = str(keyword or "").strip()
        self.page_no = max(1, int(page or 1))
        self.base = str(base or _BASE).rstrip("/")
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
        url = bili_core.build_search_url(self.base, self.keyword, self.page_no)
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


class BiliVerifyDialog(QDialog):
    """内嵌浏览器「验证」对话框：用户在软件里过一次验证码。

    打开哔哩搜索页；页面出现结果（不再是验证码页）即视为验证成功，
    关闭对话框。验证态保留在共享 profile，供后台搜索复用。
    """

    verified = Signal()  # 验证成功（检测到结果页）

    def __init__(self, base: str = "", parent=None) -> None:
        from PySide6.QtWebEngineWidgets import QWebEngineView
        super().__init__(parent)
        self.base = str(base or _BASE).rstrip("/")
        self._done = False
        self.setWindowTitle("哔哩轻小说验证")
        self.setMinimumSize(940, 680)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)
        hint = QLabel(
            "请在下方浏览器中输入关键词搜索，并手动完成图片验证码。"
            "验证通过后本窗口会自动关闭，之后 30 分钟内搜索无需再次验证。")
        hint.setWordWrap(True)
        root.addWidget(hint)

        bar = QHBoxLayout()
        self.search_edit = QLineEdit("", self)
        self.search_edit.setPlaceholderText("输入书名 / 作者 / 标签")
        self.search_btn = QPushButton("搜索", self)
        self.retry_btn = QPushButton("重试加载", self)
        self.close_btn = QPushButton("关闭", self)
        bar.addWidget(self.search_edit)
        bar.addWidget(self.search_btn)
        bar.addWidget(self.retry_btn)
        bar.addWidget(self.close_btn)
        root.addLayout(bar)

        self.view = QWebEngineView(self)
        self.webpage = _new_page(self.view)
        self.view.setPage(self.webpage)
        root.addWidget(self.view, 1)

        self.status = QLabel("请在浏览器中完成搜索与验证码", self)
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self.search_btn.clicked.connect(self._do_search)
        self.search_edit.returnPressed.connect(self._do_search)
        self.close_btn.clicked.connect(self.close)
        self.retry_btn.clicked.connect(self._retry)
        self.webpage.loadFinished.connect(self._on_loaded)

        # 加载超时看门狗：WebEngine 在某些环境会因 GPU / 网络问题既不触发
        # loadFinished 也不显示错误，页面白屏且无提示（用户「等几小时没反应」）。
        # 超时后给出可见提示 + 重试按钮，绝不静默干等，也不弹任何模态框。
        self._load_timer = QTimer(self)
        self._load_timer.setSingleShot(True)
        self._load_timer.timeout.connect(self._on_load_timeout)
        self._load_url = self.base + "/"
        self.view.setUrl(QUrl(self._load_url))
        self._load_timer.start(30000)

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
            "若反复白屏，可确认 www.bilinovel.net 是否可访问。完成后回到搜索框搜索即可。")

    def _on_loaded(self, ok: bool) -> None:
        if self._done:
            return
        self._load_timer.stop()
        if not ok:
            self.status.setText(
                "页面加载失败。请点「重试加载」或检查网络；"
                "确认 www.bilinovel.net 可访问后回到搜索框搜索即可。")
            return
        self.webpage.toHtml(self._on_html)

    def _on_html(self, html: str) -> None:
        if self._done or not html:
            return
        if bili_core.is_captcha_page(html):
            self.status.setText("请在页面中输入图片验证码完成验证。")
            return
        results = bili_core.extract_results(html, self.webpage.url().toString())
        if results:
            self.status.setText(f"验证成功，识别到 {len(results)} 条结果，正在关闭…")
            self._done = True
            self.verified.emit()
            from PySide6.QtCore import QTimer
            QTimer.singleShot(500, self.accept)
        elif bili_core.is_search_page(self.webpage.url().toString()):
            self.status.setText("请输入关键词并搜索，完成验证码后会自动关闭。")

    def closeEvent(self, event) -> None:  # noqa: N802
        self._done = True
        if getattr(self, "_load_timer", None) is not None:
            self._load_timer.stop()
        super().closeEvent(event)
