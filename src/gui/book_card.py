"""
书籍卡片组件 + 卡片列表：复刻番茄小说下载器搜索页的卡片式结果。

每张卡片显示：封面、书名、评分、标签、连载状态、字数、简介。
封面异步加载（QThread），避免阻塞界面；"换一批"时会安全销毁加载线程，
避免 "QThread: Destroyed while thread is still running" 崩溃。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, Signal, QThread, QSize, QTimer
from PySide6.QtGui import QPixmap, QImage, QPainter, QColor, QFont
from PySide6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QFrame, QAbstractItemView,
)

from . import render_quality
from . import orphan_threads as _orphan_threads
from .style import BG_CARD, BORDER, TEXT, TEXT_DIM, ACCENT, ACCENT_DARK, WARN

# 换一批时若封面线程尚未结束，保留引用直到线程结束，
# 避免销毁仍在运行的 QThread 导致进程崩溃。
# 已收敛到 gui.orphan_threads 统一登记（原先每个模块各造一套 set，
# 退出收尾时漏掉了下载弹窗那三套）。这里保留别名仅为兼容既有测试与旧引用。
_orphan_loaders = _orphan_threads.registry_set()

#: 深浅两套「书」字占位图缓存。搜索结果换一批 / 换书源时卡片会整体重建，
#: 占位图内容固定，没必要每张卡片都重新走一遍 QImage + QPainter 绘制。
_PLACEHOLDER_COVERS: dict[tuple[bool, float], QPixmap] = {}


def _tag_text(tags: str) -> str:
    return "  ".join(f"[{t}]" for t in str(tags or "").split(",")[:6])


def _label_wrapped_height(label, width: int) -> int:
    """按下述宽度计算 QLabel 真实文本高度。

    不用 ``label.heightForWidth()`` / ``sizeHint()``：文本刚 ``setText`` 时
    Qt 的布局缓存还没刷新，两者都会返回旧文本（或 1 行）的高度，导致简介
    最后一行被裁。这里直接用 QFontMetrics 现算，结果与绘制保持一致。
    """
    from PySide6.QtCore import QRect as _QRect
    text = label.text()
    fm = label.fontMetrics()
    if not text:
        return 0
    if label.wordWrap():
        rect = fm.boundingRect(_QRect(0, 0, max(40, width), 100000),
                               int(Qt.TextWordWrap), text)
        return rect.height() + 2
    return fm.height() + 2


def _measure_card_height(card, width: int) -> int:
    """按给定卡片宽度估算书卡应有的高度。

    为什么不用 ``card.sizeHint()`` / ``heightForWidth()``：QVBoxLayout 在
    「嵌套布局 + 自动换行 QLabel」组合下会少算一行（Qt 已知限制），导致简介
    最后一行被裁掉半截。这里直接对每个标签调用 ``heightForWidth`` 累加，
    结果稳定；封面高度与上下内边距作为下限兜底。
    """
    layout = card.layout()
    margins = layout.contentsMargins() if layout is not None else None
    left = margins.left() if margins is not None else 12
    right = margins.right() if margins is not None else 12
    top = margins.top() if margins is not None else 10
    bottom = margins.bottom() if margins is not None else 10
    gap = layout.spacing() if layout is not None else 12
    cover_w = card.cover.width() if getattr(card, "cover", None) is not None else 60
    text_w = max(60, width - left - right - cover_w - gap - 20)

    total = top + bottom
    labels = [card.title_label, card.meta_label, card.tag_label, card.intro_label]
    shown = [lb for lb in labels if lb is not None and (lb.isVisible() or lb.text())]
    for lb in shown:
        total += _label_wrapped_height(lb, text_w)
    if len(shown) > 1:
        # info 区固定 3px 行距（见 BookCard._build）
        total += 3 * (len(shown) - 1)
    cover_h = card.cover.height() if getattr(card, "cover", None) is not None else 80
    return max(88, total, cover_h + top + bottom)


def _intro_text(intro: str) -> str:
    text = str(intro or "")
    return text[:80] + ("…" if len(text) > 80 else "")


def _release_loader(loader: CoverLoader) -> None:
    _orphan_threads.unregister(loader)
    loader.deleteLater()


def wait_orphan_loaders(timeout_ms: int = 1200) -> int:
    """退出/重建窗口前统一收尾孤儿封面线程，返回仍在运行的数量。

    为什么需要：封面线程刻意不设 parent（卡片销毁时不能连带杀掉），只靠
    全局登记表持有引用。若宿主在它们跑完前就被销毁（退出程序、重建主窗口），
    Qt 会在对象析构时直接 abort——用户侧表现为「关窗口后进程崩溃/残留」。

    实现已迁移到 ``gui.orphan_threads.shutdown_all``（同一处收尾所有孤儿线程，
    不再区分封面/目录/超分）。此函数保留原名，供既有调用方与测试使用。
    """
    if alive_now := _orphan_threads.alive():
        for loader in alive_now:
            try:
                loader.requestInterruption()
                loader.quit()
            except RuntimeError:
                pass
            try:
                loader.wait(max(0, int(timeout_ms)))
            except RuntimeError:
                pass
    return len(_orphan_threads.alive())


class CoverLoader(QThread):
    """异步加载封面图片。"""

    loaded = Signal(str, QImage)  # url, image

    def __init__(self, url: str, app_aid: str = "", title: str = "",
                 timeout: int = 6) -> None:
        # 不设 parent：宿主卡片销毁时不要连带销毁可能仍在运行的线程
        super().__init__()
        self.url = str(url or "")
        # 单张封面的网络超时（秒）。封面是「有更好、没有就占位图」的锦上添花
        # 资源，不该按接口标准 10 秒等；底层失败后还会再走一遍指纹兜底，
        # 10 秒起步会让慢网络下几十张卡片一直挂着、退出也收不干净。
        self.timeout = int(timeout)
        # 文库8 App API 封面是 POST + base64 表单返回的二进制图片，
        # 不是普通 HTTP URL。搜索结果只带 aid，封面由这里异步补齐，
        # 避免为了封面拖慢搜索线程。
        self.app_aid = str(app_aid or "").strip()
        # 书名用于严格匹配 Bangumi 官方高清大图（括号别名参与匹配）
        self.title = str(title or "")
        # 从创建起就纳入全局追踪：结束时自动释放；程序退出时由主窗口统一停止。
        # 否则卡片被 deleteLater 后，运行中的线程随即被 GC 销毁，触发
        # "QThread: Destroyed while thread is still running" 警告。
        _orphan_threads.register(self)
        self.finished.connect(lambda l=self: _release_loader(l))

    def run(self) -> None:
        try:
            # 退出流程已开始时直接放弃：Qt 的 requestInterruption 在 start() 前
            # 发出的请求会被重置，所以先消费一次待中断名单。
            if _orphan_threads.take_pending_interrupt(self):
                return
            # 文库8（无论是否带 app_aid）优先取 Bangumi 官方高清大图，
            # 未命中再回退原通道（图片直链 / App API 二进制接口）。
            aid = self.app_aid
            if aid and not self.isInterruptionRequested():
                from .wenku8_core.wenku8_official_cover import fetch_official_cover
                official = fetch_official_cover(aid, self.title)
                # 网络调用期间用户可能已翻页：信号此时已断开，尽早退出避免白做后续请求
                if self.isInterruptionRequested():
                    return
                if official:
                    img = QImage.fromData(official)
                    if not img.isNull():
                        self.loaded.emit(aid, img)
                        return
            if self.app_aid and not self.isInterruptionRequested():
                from .wenku8_core.wenku8_app_api import fetch_cover_data
                # 图片直链优先（参考项目同款），失败回退 App API 二进制接口
                raw = fetch_cover_data(self.app_aid)
                if self.isInterruptionRequested():
                    return
                img = QImage.fromData(raw) if raw else QImage()
                if not img.isNull():
                    self.loaded.emit(self.app_aid, img)
                    return
                # App API 返回空/坏图时不能无条件 return：书源往往同时给了
                # cover_url 直链，这里要继续往下走兜底通道，否则封面显示不出来。
            # 无 cover_aid 时走 cover URL。裸 requests.get 会被 img CDN 403
            #（返回 HTML 错误页）——这是全部书封面变占位图的根因。统一走
            # cover_helper 的智能入口（含官方大图 + 带头小图兜底）。
            if not self.url or self.isInterruptionRequested():
                return
            from .cover_helper import fetch_cover_smart
            # 用实例上的 timeout（默认 6 秒），而不是底层默认的 10 秒：
            # 底层失败后还会再走一遍指纹兜底，长超时会翻倍。
            raw = fetch_cover_smart(self.url, self.title, timeout=self.timeout)
            if self.isInterruptionRequested():
                return
            img = QImage.fromData(raw) if raw else QImage()
            if not img.isNull():
                self.loaded.emit(self.url, img)
        except Exception:  # noqa: BLE001
            pass


class BookCard(QFrame):
    """单本书卡片。"""

    clicked = Signal(dict)

    def __init__(self, book: Dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        self.book = book
        self._loader: Optional[CoverLoader] = None
        self._cover_img: Optional[QImage] = None
        self._dark = True
        # 强调色由主窗口统一下发，避免书卡沿用默认紫造成换色后色系漂移
        self._accent = ACCENT
        self._accent_ink = ACCENT_DARK
        self.setObjectName("bookCard")
        self._apply_style()
        self.setCursor(Qt.PointingHandCursor)
        self._build()

    # ------------------------------------------------------------------ 样式

    def _apply_style(self) -> None:
        # 玻璃质感（ui_glass 开关）：开启时卡片同色相半透明 + 柔光边 + 大圆角；
        # 关闭时恢复原实心卡片。hover 始终用原强调色（主题色圆点/重染逻辑不变）。
        from .style import glass_effect_enabled, GLASS_SURFACE, GLASS_RADIUS
        hover = self._accent if self._dark else self._accent_ink
        if glass_effect_enabled():
            surface = GLASS_SURFACE[bool(self._dark)]
            bg, bd, radius = surface["page"], surface["edge"], GLASS_RADIUS
        else:
            bg = BG_CARD if self._dark else "#ffffff"
            bd = BORDER if self._dark else "#e5e5e5"
            radius = 8
        self.setStyleSheet(f"""
            QFrame#bookCard {{ background-color: {bg}; border: 1px solid {bd};
                               border-radius: {radius}px; }}
            QFrame#bookCard:hover {{ border: 1px solid {hover}; }}
        """)

    def set_accent(self, color: str, ink: str = "") -> None:
        """接收主窗口统一强调色；ink 是浅色主题下用于文字的深色版本。"""
        self._accent = color or ACCENT
        self._accent_ink = ink or ACCENT_DARK
        self.refresh_theme(self._dark)

    def refresh_theme(self, dark: bool) -> None:
        self._dark = dark
        self._apply_style()
        self._placeholder_cover()
        # 文字颜色也需跟随主题：深色主题的浅灰/淡紫在白底上不可读
        title_c = TEXT if dark else "#2a2a2a"
        meta_c = self._accent if dark else self._accent_ink
        dim_c = TEXT_DIM if dark else "#666666"
        score_c = WARN if dark else "#e65100"
        if getattr(self, "title_label", None):
            self.title_label.setStyleSheet(
                f"color: {title_c}; font-size: 14px; font-weight: bold;")
        if getattr(self, "score_label", None):
            self.score_label.setStyleSheet(f"color: {score_c}; font-size: 12px;")
        if getattr(self, "meta_label", None):
            self.meta_label.setStyleSheet(f"color: {meta_c}; font-size: 11px;")
        if getattr(self, "tag_label", None):
            self.tag_label.setStyleSheet(f"color: {dim_c}; font-size: 11px;")
        if getattr(self, "intro_label", None):
            self.intro_label.setStyleSheet(f"color: {dim_c}; font-size: 11px;")

    # ------------------------------------------------------------------ 内容

    def _build(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)

        # 封面
        self.cover = QLabel()
        self.cover.setFixedSize(60, 80)
        self.cover.setAlignment(Qt.AlignCenter)
        self.cover.setStyleSheet("background: transparent; border-radius:4px;")
        self._placeholder_cover()
        layout.addWidget(self.cover, 0, Qt.AlignTop)

        # 文字区
        info = QVBoxLayout()
        info.setSpacing(3)

        # 书名 + 评分
        head = QHBoxLayout()
        self.title_label = QLabel(self.book.get("title", "未知书名"))
        self.title_label.setStyleSheet(
            f"color: {TEXT if self._dark else '#2a2a2a'}; font-size: 14px; font-weight: bold;")
        self.title_label.setWordWrap(True)
        head.addWidget(self.title_label, 1)
        score = str(self.book.get("score", "") or "")
        self.score_label = QLabel(f"⭐ {score}" if score else "")
        self.score_label.setVisible(bool(score))
        self.score_label.setStyleSheet(
            f"color: {WARN if self._dark else '#e65100'}; font-size: 12px;")
        head.addWidget(self.score_label, 0, Qt.AlignRight)
        info.addLayout(head)

        # 状态 + 字数 + 作者
        status = "已完结" if self.book.get("is_over") else "连载中"
        self.meta_label = QLabel(
            f"{status} · {self.book.get('words_num', '—')} · {self.book.get('author', '')}"
        )
        self.meta_label.setStyleSheet(
            f"color: {self._accent if self._dark else self._accent_ink}; font-size: 11px;")
        info.addWidget(self.meta_label)

        # 标签
        tags = str(self.book.get("tags", "") or "")
        self.tag_label = QLabel(_tag_text(tags))
        self.tag_label.setVisible(bool(tags))
        self.tag_label.setStyleSheet(
            f"color: {TEXT_DIM if self._dark else '#666666'}; font-size: 11px;")
        self.tag_label.setWordWrap(True)
        info.addWidget(self.tag_label)

        # 简介
        intro = str(self.book.get("intro", "") or "")
        self.intro_label = QLabel(_intro_text(intro))
        self.intro_label.setVisible(bool(intro))
        self.intro_label.setStyleSheet(
            f"color: {TEXT_DIM if self._dark else '#666666'}; font-size: 11px;")
        self.intro_label.setWordWrap(True)
        info.addWidget(self.intro_label)

        layout.addLayout(info, 1)

        self._bind_cover()

    def _bind_cover(self) -> None:
        """按当前 book 启动异步封面加载（构造与复用时共用）。"""
        cover_url = self.book.get("cover", "")
        cover_aid = str(self.book.get("cover_aid", "") or "").strip()
        # 文库8兜底：目录/网页结果可能只给 id 没有 cover_aid，按 aid 构造
        # 官方 CDN 直链（fetch_cover_data 通道最稳），避免走裸 URL 时被 403。
        if not cover_aid and not cover_url \
                and str(self.book.get("source", "")) == "wenku8" \
                and str(self.book.get("id", "")).isdigit():
            cover_aid = str(self.book["id"])
        if cover_aid or cover_url:
            self._loader = CoverLoader(
                cover_url, app_aid=cover_aid,
                title=str(self.book.get("title", "") or ""))
            self._loader.loaded.connect(self._on_cover)
            self._loader.start()

    def set_book(self, book: Dict[str, Any]) -> None:
        """原地换一本书，供搜索换批 / 翻页复用卡片，避免整体销毁重建。"""
        self.dispose()  # 先停掉上一本书的封面线程，防止旧图回灌
        self.book = book
        self._cover_img = None
        title = str(book.get("title", "未知书名") or "未知书名")
        self.title_label.setText(title)
        self.title_label.setToolTip(title)
        score = str(book.get("score", "") or "")
        self.score_label.setText(f"⭐ {score}" if score else "")
        self.score_label.setVisible(bool(score))
        status = "已完结" if book.get("is_over") else "连载中"
        self.meta_label.setText(
            f"{status} · {book.get('words_num', '—')} · {book.get('author', '')}")
        tags = str(book.get("tags", "") or "")
        self.tag_label.setText(_tag_text(tags))
        self.tag_label.setVisible(bool(tags))
        intro = str(book.get("intro", "") or "")
        self.intro_label.setText(_intro_text(intro))
        self.intro_label.setVisible(bool(intro))
        self._placeholder_cover()
        self._bind_cover()

    def _set_cover_pixmap(self, img: QImage) -> None:
        W, H = render_quality.hidpi_pixels(60, 80)
        mode = Qt.SmoothTransformation if render_quality.enabled() \
            else Qt.FastTransformation
        pm = QPixmap.fromImage(img).scaled(W, H, Qt.KeepAspectRatio, mode)
        self.cover.setPixmap(render_quality.mark_hidpi(pm))

    def _placeholder_cover(self) -> None:
        if self._cover_img is not None and not self._cover_img.isNull():
            self._set_cover_pixmap(self._cover_img)
            return
        # 只读不改 _PLACEHOLDER_COVERS，不需要 global（旧代码声明了却从未赋值）。
        # 缓存写入在后面用下标赋值完成，dict 原地修改无需 global 声明。
        dpr = render_quality.device_scale()
        key = (self._dark, dpr)
        pm = _PLACEHOLDER_COVERS.get(key)
        if pm is None:
            W, H = render_quality.hidpi_pixels(60, 80)
            img = QImage(W, H, QImage.Format_RGB32)
            img.fill(QColor("#3a3a3a" if self._dark else "#e8e8e8"))
            p = QPainter(img)
            render_quality.apply_painter(p, text=True)
            p.setPen(QColor("#888888" if self._dark else "#aaaaaa"))
            f = QFont("Microsoft YaHei", max(12, int(20 * dpr)))
            p.setFont(f)
            p.drawText(img.rect(), Qt.AlignCenter, "书")
            p.end()
            pm = QPixmap.fromImage(img)
            pm.setDevicePixelRatio(dpr)
            _PLACEHOLDER_COVERS[key] = pm
        self.cover.setPixmap(pm)

    def _on_cover(self, url: str, img: QImage) -> None:
        # Qt 对已投递的 queued 信号，disconnect 不会撤销事件队列里的那一条。
        # 换一批时卡片被复用，旧 loader 的迟到结果会把新书封面盖成上一本书的。
        # sender() 精确识别来源，只接受当前 loader 的结果。
        sender = self.sender()
        if sender is not None:
            if sender is not self._loader:
                return
        elif self._loader is None:
            # 拿不到 sender 的极端情况下，至少别让已销毁卡片的图回灌
            return
        if not img.isNull():
            self._cover_img = img
            self._set_cover_pixmap(img)

    def dispose(self) -> None:
        """销毁前安全处理仍在运行的封面线程。

        封面线程可能在 finished 回调里被 _release_loader -> deleteLater 回收，
        此时 C++ 对象已失效，直接 isRunning()/wait() 会抛
        "Internal C++ object already deleted"。先用 shiboken 校验有效性，
        再兜底捕获 RuntimeError，保证快速连续搜索（换书源/连点）不崩溃。
        """
        loader = self._loader
        if loader is None:
            return
        self._loader = None
        try:
            loader.loaded.disconnect(self._on_cover)
        except (RuntimeError, TypeError):  # noqa: BLE001
            pass
        # loader 已在 __init__ 纳入 _orphan_loaders 并连接了自释放。
        # 关键：先请求协作中断，让 run() 在网络调用返回后立即退出；否则旧策略
        # 对每张卡片 wait(1200ms)，20 张卡片的搜索结果重建会串行阻塞主线程
        # 最坏约 24 秒（翻页/换源时"未响应"的主因）。短等待即可，超时由退出
        # 流程的 stop_all / 全局追踪统一收尾，绝不 terminate（会丢信号/崩溃）。
        try:
            try:
                from shiboken6 import isValid  # type: ignore
                alive = isValid(loader)
            except Exception:  # noqa: BLE001
                alive = True
            if alive and loader.isRunning():
                try:
                    loader.requestInterruption()
                except RuntimeError:  # noqa: BLE001
                    pass
                loader.wait(150)
        except RuntimeError:  # noqa: BLE001
            pass

    def mousePressEvent(self, event) -> None:
        self.clicked.emit(self.book)
        super().mousePressEvent(event)


class BookCardList(QListWidget):
    """卡片式书籍列表。

    滚动手感对齐业界标准（Flutter / macOS 列表）：
    - 按像素滚动（ScrollPerPixel），配合全局平滑滚动过滤器做缓动，滚轮不再
      一格蹦一整张卡片；
    - 细圆角滚动条 + 悬停加深，明暗主题自适应；
    - 统一对象名，样式只作用于搜索结果列表，不污染其他 QListWidget。
    """

    book_selected = Signal(dict)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("bookCardList")
        self.setSelectionMode(QListWidget.SingleSelection)
        # 关键：按像素滚动。QListWidget 默认按「项」滚动，卡片很高时滚轮一格
        # 跳一整张、非常生硬；改成像素后全局缓动动画才能逐帧平滑推进。
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self._dark_theme = True
        self._accent = ACCENT
        self._accent_ink = ACCENT_DARK
        self._apply_scrollbar_style()
        self.setStyleSheet(self._base_style() + self._scrollbar_css())
        self.itemClicked.connect(self._on_item_clicked)

    # ---- 滚动条样式（明暗主题自适应，业界细条风格） ----
    def _base_style(self) -> str:
        return """
            QListWidget#bookCardList { background: transparent; border: none; }
            QListWidget#bookCardList::item { border: none; padding: 2px; }
            QListWidget#bookCardList::item:selected { background: transparent; }
        """

    def _apply_scrollbar_style(self) -> None:
        handle = "#4a4a4a" if self._dark_theme else "#c8c8c8"
        hover = "#6a6a6a" if self._dark_theme else "#a9a9a9"
        self._scrollbar_css_text = f"""
            QListWidget#bookCardList QScrollBar:vertical {{
                background: transparent; width: 8px; margin: 2px 0px 2px 0px;
                border: none;
            }}
            QListWidget#bookCardList QScrollBar::handle:vertical {{
                background: {handle}; border-radius: 4px; min-height: 36px;
                margin: 0px 2px;
            }}
            QListWidget#bookCardList QScrollBar::handle:vertical:hover {{
                background: {hover};
            }}
            QListWidget#bookCardList QScrollBar::add-line:vertical,
            QListWidget#bookCardList QScrollBar::sub-line:vertical {{
                height: 0px; width: 0px; border: none; background: transparent;
            }}
            QListWidget#bookCardList QScrollBar::add-page:vertical,
            QListWidget#bookCardList QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
        """

    def _scrollbar_css(self) -> str:
        return getattr(self, "_scrollbar_css_text", "")

    def _refresh_style(self) -> None:
        """重刷列表样式（主题切换后调用），保留卡片本身的内联样式。"""
        self.setStyleSheet(self._base_style() + self._scrollbar_css())

    def set_books(self, books: List[Dict[str, Any]]) -> None:
        """换一批搜索结果：复用已有卡片，只更新内容。

        原实现先 dispose 全部旧卡片再 clear + 新建 20 张，离屏实测约 31ms，
        用户能明显感到「换一批 / 切书源」顿一下。卡片里的按钮、布局、样式
        与 QSS 重解析都集中在构造阶段，复用后这些都省掉了。
        """
        n = len(books)
        while self.count() < n:
            item = QListWidgetItem()
            card = BookCard({}, self)
            # 卡片默认按深色构造；浅色主题下搜索结果出来时必须继承列表当前
            # 主题，否则新卡片文字/底色会残留深色（主题切换只刷新已有卡片）。
            if not self._dark_theme:
                card.refresh_theme(False)
            card.set_accent(self._accent, self._accent_ink)
            card.clicked.connect(lambda b: self.book_selected.emit(b))
            self.addItem(item)
            self.setItemWidget(item, card)
        for i, book in enumerate(books):
            item = self.item(i)
            card = self.itemWidget(item)
            item.setHidden(False)
            if isinstance(card, BookCard):
                card.set_book(book)
        self.relayout_items()
        # 多余卡片隐藏并停封面线程，但不销毁：下次换批还能直接复用
        for i in range(n, self.count()):
            item = self.item(i)
            if not item.isHidden():
                item.setHidden(True)
            card = self.itemWidget(item)
            if isinstance(card, BookCard):
                card.dispose()

    def set_accent(self, color: str, ink: str = "") -> None:
        """统一刷新列表与所有复用卡片的强调色。"""
        self._accent = color or ACCENT
        self._accent_ink = ink or ACCENT_DARK
        for i in range(self.count()):
            card = self.itemWidget(self.item(i))
            if isinstance(card, BookCard):
                card.set_accent(self._accent, self._accent_ink)

    def refresh_theme(self, dark: bool) -> None:
        self._dark_theme = bool(dark)
        self._apply_scrollbar_style()
        self._refresh_style()
        for i in range(self.count()):
            card = self.itemWidget(self.item(i))
            if isinstance(card, BookCard):
                card.refresh_theme(dark)

    def refresh_glass(self) -> None:
        """玻璃质感开关切换后调用：重刷每张书卡的内联样式（即时生效）。"""
        for i in range(self.count()):
            card = self.itemWidget(self.item(i))
            if isinstance(card, BookCard):
                card._apply_style()

    def _on_item_clicked(self, item) -> None:
        card = self.itemWidget(item)
        if isinstance(card, BookCard):
            self.book_selected.emit(card.book)

    # ------------------------------------------------------------------ 高度自适应

    def relayout_items(self) -> None:
        """按当前列表宽度重算每张卡片的行高。

        根因：原实现用 ``card.sizeHint()`` 直接当 item 高度，而 sizeHint 是在
        卡片默认宽度（约 333px，未布局时）下算出来的——宽度一变，简介的换行
        行数就变，item 高度却还是旧值，多出来的那一行被 QLabel 裁掉半截
        （用户看到的就是"简介文字被切一半"）。这里按真实视口宽度调用
        heightForWidth 重新取高度，宽度过窄时留出最低高度兜底。
        """
        w = max(240, self.viewport().width() - 8)
        for i in range(self.count()):
            item = self.item(i)
            card = self.itemWidget(item)
            if not isinstance(card, BookCard):
                continue
            # +4 是列表 item 的上下 padding（QSS: ::item { padding: 2px; }），
            # 不计入的话卡片会被压掉 4px，简介最后一行仍会缺一角。
            item.setSizeHint(QSize(w, _measure_card_height(card, w) + 4))

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        # 宽度变化会让简介换行行数变化，延后一帧重排，避免在布局过程中反复设置
        if not hasattr(self, "_relayout_timer"):
            self._relayout_timer = QTimer(self)
            self._relayout_timer.setSingleShot(True)
            self._relayout_timer.setInterval(0)
            self._relayout_timer.timeout.connect(self.relayout_items)
        self._relayout_timer.start()
