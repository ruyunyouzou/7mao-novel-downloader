"""哔哩轻小说 BookSource —— 融合 packer 的算法还原 + bestnite 的浏览器兜底。

两条路径：
1. 主路径（纯算法，快）：解析 chapterlog.js → LCG 还原段落 → 清理广告/隐藏诱饵；
2. 兜底路径（浏览器，稳）：算法解析失败时用 Playwright 执行脚本、按 computedStyle
   删除隐藏元素（bestnite 方案）；拿到结果后再用算法做二次校正。

对接宿主 build_txt：实现 fetch_detail / fetch_catalog / context /
prefetch_texts / chapter_text / get_image，复用 TXT/EPUB 导出、题图尾图、
字体与文件名模板等全部能力。
"""

from __future__ import annotations

import re
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

try:
    from gui.qimao_core import BookSource
except ImportError:  # 顶层模块兜底
    from qimao_core import BookSource  # type: ignore

from ..image_sniff import is_image_bytes
from ..thread_session import thread_session
from ..user_agents import BILI_ANDROID_UA, BILI_UA_POOL, DESKTOP_CHROME_124
from . import chapterlog, restore, fontmap
from .browser import BrowserFallback
from .chapterlog import ShuffleParams

# 下载候选域名：.net 实测可达，.com 为同站镜像（目录/正文结构一致）。
# 注意：linovelib.com 虽然 301 可达，但它的目录页/正文页是另一套 HTML 模板
# （无 #volumes .catalog-volume / .volume-chapters），切过去会让 fetch_catalog
# 解析出空目录、误报「目录获取为空（可能被风控或站点改版）」。因此下载内核
# 的域名兜底只保留结构一致的两个站点；linovelib 仅用于搜索通道兼容。
# 默认走 .net；单个域名失败时在 _get() 中自动切换，避免整本下载卡死。
_SITE_CANDIDATES = (
    "https://www.bilinovel.net",
    "https://www.bilinovel.com",
)
_SITE = _SITE_CANDIDATES[0]
_SITE_ALT = _SITE_CANDIDATES[1]  # 兼容旧代码引用
_CANDIDATE_HOSTS = frozenset(urlsplit(s).netloc for s in _SITE_CANDIDATES)

# 正文并发上限。真实站点压测（2026-12-03）：并发 6 持续 36 请求零 429、
# 5.9 req/s；并发 8~16 因服务端响应变慢收益递减。取 8 作为上限，配合
# 预约式限流器的 gap 自适应——宽松环境多请求并行重叠，严格环境由 gap 收口。
# 保留常量便于测试注入 / 后续按实机反馈微调。
_TEXT_WORKERS = 8
# 图片并发上限。图片域名（img.bilinovel.com）与主站不同域，预取阶段**不走**
# _img_limiter（否则并发失去意义），因此并发度由本常量单独控制。
# 取 8 与正文同档：图床无正文那套频控，实测提高并发直接线性缩短耗时；
# 失败有魔数校验 + 补抓 + 渲染阶段兜底三重保险，提高并发不会降低出图率。
_IMG_WORKERS = 8
_UA = BILI_ANDROID_UA
# 借鉴番茄内核的 UA 轮换：并发预取时每线程用不同 UA 错开，降低被识别为
# 脚本的概率；同时每线程持有独立 Session 复用 TCP 连接（番茄 threading.local
# 方案）。仅用于并发预取的工作线程，主流程仍用调用方传入的 session。
_UA_POOL = (
    _UA,
    *BILI_UA_POOL,
)
_WORKER_TLS = threading.local()
# 图片下载线程专属 Session 池（与正文链路分开：不同域名，连接池不互抢）
_IMAGE_TLS = threading.local()

_ID_RE = re.compile(r"(?:linovelib\.com|bilinovel\.(?:com|net))/(?:novel|download)/(\d+)")
_CHAPTER_ID_IN_URL = re.compile(r"/novel/(\d+)/(\d+)\.html")
_PAGE_URL_RE = re.compile(r"url_previous:['\"]([^'\"]*)['\"],url_next:['\"]([^'\"]*)['\"]")
_IMG_MARK = "[[WENKU8IMG:{}]]"
_IMG_MARK_RE = re.compile(r"\[\[WENKU8IMG:([^\]]+)\]\]")
# 目录里失效章节的占位形式（ShqWW/bilinovel-download 的 check_url 同款）
_BROKEN_URL_RE = re.compile(r"javascript|(?:^|[:/])\bcid\b", re.I)


def is_broken_chapter_url(url: str) -> bool:
    """目录里失效章节链接：``javascript:;`` 或含 ``cid`` 占位，抓不到正文。"""
    return bool(_BROKEN_URL_RE.search(str(url or "")))


def nav_url_from_html(html: str, which: str = "next", base: str = "") -> str:
    """从章节 HTML 的 ReadParams 里取「上一页/下一页」链接，修补失效章节 URL。

    对标 ShqWW/bilinovel-download 的 ``get_prev_url`` / 正向修复：失效章节本身
    抓不到，但相邻章的翻页导航里带着它的真实 URL。
    """
    match = _PAGE_URL_RE.search(html or "")
    if not match:
        return ""
    raw = match.group(1) if which == "prev" else match.group(2)
    if not raw:
        return ""
    if raw.startswith("http"):
        return raw
    return urljoin(base or _SITE, raw)


def dedup_illustration_images(texts, catalog=None) -> list:
    """彩页插图去重：插图章里删掉正文已出现的图片标记，避免 EPUB 重复内嵌。

    ShqWW/bilinovel-download 的做法是「彩页生成后删掉正文里已出现的 img 行」。
    我们这边图片以 ``[[WENKU8IMG:url]]`` 标记承载，因此在全书预取完成后做一次
    纯字符串后处理即可：收集所有非插图章的图片 URL，从插图章文本里删掉这些标记。

    - 只删除图片标记行，绝不动正文文字；
    - 无 catalog 时按「含图多的章是正文、含图少的是彩页」启发式兜底，宁可不删。
    """
    marks = [_IMG_MARK_RE.findall(t or "") for t in texts]
    if not any(marks):
        return list(texts)

    illustration_idx = set()
    if catalog is not None:
        for i, ch in enumerate(catalog):
            title = str((ch or {}).get("title") or "")
            if re.search(r"插图|插画|插圖|彩页|彩頁", title):
                illustration_idx.add(i)
    # 无目录信息时不猜：只有「某章图片是其他章图片的真子集」才视为彩页
    if catalog is None:
        for i, urls in enumerate(marks):
            if not urls:
                continue
            for j, other in enumerate(marks):
                if i == j or not other:
                    continue
                if set(urls) < set(other):
                    illustration_idx.add(i)
                    break
    if not illustration_idx:
        return list(texts)

    # 正文章（非插图章）出现过的全部图片 URL
    body_urls = set()
    for i, urls in enumerate(marks):
        if i not in illustration_idx:
            body_urls.update(urls)
    if not body_urls:
        return list(texts)

    result = []
    for i, text in enumerate(texts):
        if i in illustration_idx and text:
            # 只删「正文已收录」的图片标记，保留插图章独有图片
            text = _IMG_MARK_RE.sub(
                lambda m: "" if m.group(1) in body_urls else m.group(0), text)
            # 清理因删除产生的空行（连续 3+ 换行压成 1 个）
            text = re.sub(r"\n{3,}", "\n\n", text)
        result.append(text)
    return result


class BiliError(Exception):
    """哔哩内核错误。"""


class BiliRateLimiter:
    """固定间隔限流（移植 packer 的 RateLimitInterceptor 固定间隔策略）。

    吞吐模型：预约式放行下 **吞吐 = 1/gap，与并发数无关**——并发只让网络 I/O
    重叠，不能突破 gap 定的速率上限。所以 gap 定得保守时，8 并发与 1 并发
    吞吐完全一样（实测两者都是 0.26 req/s），并发能力被白白浪费。

    2026-12-06 实测（沙箱出口 101.43.158.205，书 3361，每档 10 请求）：
        并发 1 → 1.02 req/s  零429
        并发 8 → 5.04 req/s  零429
        并发 12 → 6.77 req/s 零429（最快档，均延迟 1.25s）
        并发 16 → 6.38 req/s 零429（收益递减）
    站点频控极宽松，旧默认 4.0s（0.26 req/s）比实测安全水位慢 26 倍。
    """

    def __init__(self, times: int = 15, per_seconds: float = 60.0) -> None:
        self.gap = per_seconds / max(1, times)
        # 下一个可用时间槽。预约式放行：每个 wait 领走一个互不重叠的槽位，
        # 锁外 sleep 到自己的槽位时间，避免「持锁 sleep」把并发线程彻底串行化。
        self._next_slot = 0.0
        self._last = 0.0  # 兼容旧代码/测试读取
        self._lock = threading.Lock()

    def set_gap(self, gap: float) -> None:
        """动态改写间隔（提速开关用）。下一次 wait() 立即按新值执行。"""
        with self._lock:
            self.gap = max(0.0, float(gap))

    def wait(self) -> None:
        # 借鉴文库8 _SiteGate / 番茄并发预取：请求速率仍由 gap 严格限制，
        # 但各线程在「锁外」等到自己的槽位，网络 I/O 得以流水线重叠。
        # 旧实现持锁 sleep，4 个并发线程实际退化成完全串行（每 gap 秒一个），
        # 单请求 ~0.6s 时网络耗时无法重叠，这就是「狂暴也快不起来」的根因。
        with self._lock:
            now = time.monotonic()
            slot = self._next_slot if self._next_slot > now else now
            self._next_slot = slot + self.gap
            self._last = slot
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)


class BiliBookSource(BookSource):
    """哔哩轻小说章节源。book_id 为小说 ID 或完整 URL。"""

    source_key = "bilinovel"
    name = "哔哩轻小说内核"

    def __init__(self, use_browser_fallback: bool = True,
                 browser_headless: bool = True) -> None:
        self.base_url = _SITE
        self._base_url_index = 0
        # 正文限流：默认按实测安全水位起步（见 BiliRateLimiter 文档的压测表）。
        # 旧值 15 次/分钟（4.0s）会把吞吐锁死在 0.26 req/s，比实测零 429 的
        # 6.77 req/s 慢 26 倍，且 8 并发完全浪费。取 1.0s（1 req/s）作为
        # 未开提速时的保守默认——仍比旧值快 4 倍，且远低于实测 429 临界点。
        self._limiter = BiliRateLimiter(times=60, per_seconds=60.0)
        # 图片限流器：预取阶段故意绕开它（见 _prefetch_images），仅兜底路径用。
        self._img_limiter = BiliRateLimiter(10, 60.0)
        # 下载提速控制器（可选）：未挂载时行为与原版逐次等价
        self._speedup = None
        self._chapterlog_cache: Dict[str, Optional[str]] = {}
        self._param_cache: Dict[Tuple[int, int], Optional[ShuffleParams]] = {}
        self._detail_cache: Dict[str, Dict] = {}
        self._catalog_cache: Dict[str, List[Dict]] = {}
        # 每卷封面 URL（目录页 li.volume-cover img[data-src]，按卷名索引）
        self._volume_cover_urls: Dict[str, str] = {}
        # 正文缓存：分卷导出时多次 build_txt 复用同一份正文，全书只抓一次网络
        self._text_cache: Dict[str, str] = {}
        self._lock = threading.RLock()
        self._use_browser = use_browser_fallback and BrowserFallback.available()
        self._browser = BrowserFallback(headless=browser_headless) if self._use_browser else None
        self._image_cache: Dict[str, bytes] = {}

    # ---------------------------------------------------------------- 网络

    @staticmethod
    def normalize_id(book_id: str) -> str:
        text = str(book_id or "").strip()
        match = _ID_RE.search(text)
        return match.group(1) if match else (text if text.isdigit() else text)

    def _session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({
            "User-Agent": _UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Cookie": "night=0",
            "Referer": self.base_url,
        })
        return s

    def _image_session(self) -> requests.Session:
        """图片下载线程专属 Session（复用 TCP/TLS 连接）。

        每张图每次重试都新建 Session 会让每张图都付一次 TCP+TLS 握手；
        文库8图床实测握手占掉近一半耗时（复用 7.1s vs 新建 14.0s）。
        requests.Session 非线程安全，故用 thread-local 每线程独立持有。

        与 ``_worker_session`` 分开：图片域名（img.bilinovel.com）与主站
        不同域，连接池分开可避免与正文链路抢带宽，也让策略改头不影响正文。
        """
        return thread_session(self._session, holder=_IMAGE_TLS)

    def _worker_session(self, base: Optional[requests.Session]):
        """并发预取工作线程的独立 Session（番茄 threading.local 方案）。

        - 每个工作线程持有一个独立 Session，复用 TCP 连接、错开 UA，降低
          风控率；不共享主线程 Session 的 CookieJar/连接池，避免并发竞争。
        - ``base`` 为 None（测试桩/无登录态）时原样返回 None，保持旧行为。
        - 主线程（base 传入且无并发）不会被替换——只在工作线程里生效。
        """
        if base is None:
            return None
        existing = getattr(_WORKER_TLS, "session", None)
        if existing is not None:
            return existing
        s = self._session()
        # 继承调用方 session 的关键状态（如登录 Cookie / 自定义头）
        try:
            s.cookies.update(base.cookies)
        except Exception:  # noqa: BLE001
            pass
        try:
            for key in ("Cookie", "Referer", "Accept-Language"):
                if key in base.headers:
                    s.headers[key] = base.headers[key]
        except Exception:  # noqa: BLE001
            pass
        # 每线程固定一个不同 UA，错开指纹
        idx = getattr(_WORKER_TLS, "ua_index", None)
        if idx is None:
            idx = threading.get_ident() % len(_UA_POOL)
            _WORKER_TLS.ua_index = idx
        s.headers["User-Agent"] = _UA_POOL[idx]
        _WORKER_TLS.session = s
        return s

    def _switch_domain(self, url: str,
                       session: Optional[requests.Session] = None) -> str:
        """请求失败后切到下一个候选域名，返回改写后的 URL。

        只改写站点自身域名；图片/第三方域名（如 img.bilinovel.com）保持原样，
        避免把插图地址错误换成主站域名导致 404。
        """
        parts = urlsplit(url)
        if parts.netloc not in _CANDIDATE_HOSTS:
            return url
        for offset in range(1, len(_SITE_CANDIDATES) + 1):
            idx = (self._base_url_index + offset) % len(_SITE_CANDIDATES)
            host = urlsplit(_SITE_CANDIDATES[idx]).netloc
            if host == parts.netloc:
                continue
            self._base_url_index = idx
            self.base_url = _SITE_CANDIDATES[idx]
            if session is not None:
                session.headers.update({"Referer": self.base_url + "/"})
            return urlunsplit((parts.scheme, host, parts.path,
                               parts.query, parts.fragment))
        return url

    def attach_speedup(self, controller, *, fresh_run: bool = False) -> None:
        """挂载下载提速控制器（仅哔哩插件在任务开启提速时调用）。

        控制器未挂载或处于关闭态时，限流器 gap 保持 4.0s，下载行为与旧版一致。
        """
        self._speedup = controller
        if controller is not None:
            controller.attach_limiter(self._limiter, fresh_run=fresh_run)

    def _get(self, session: requests.Session, url: str,
             image: bool = False, retries: int = 3) -> requests.Response:
        limiter = self._img_limiter if image else self._limiter
        last_error: Optional[Exception] = None
        for attempt in range(retries):
            # 全局 429 冷却：任一线程撞 429 后，所有线程的后续请求都先过
            # 冷却窗口（对齐文库8 _SiteGate.slot()），避免冷却期内继续狂发。
            if self._speedup is not None:
                self._speedup.wait_cooldown()
            limiter.wait()
            try:
                resp = session.get(url, timeout=30)
                if resp.status_code == 429:
                    # 提速期间撞 429：立刻回退保守值 + 冷却，保证下载最终成功
                    if self._speedup is not None:
                        self._speedup.on_429()
                    raise BiliError("HTTP 429 Too Many Requests")
                resp.raise_for_status()
                # 提速期间：一次成功请求，供控制器统计并渐进恢复（撞 429 回退后的回升）
                if self._speedup is not None:
                    try:
                        self._speedup.note_success()
                    except Exception:  # noqa: BLE001 - 控制器异常绝不影响下载
                        pass
                return resp
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < retries - 1:
                    # 429 冷却（非 429 的普通失败仍走原来的短退避）
                    if self._speedup is not None:
                        self._speedup.wait_cooldown()
                    switched = self._switch_domain(url, session)
                    if switched != url:
                        url = switched
                    time.sleep(1.5 * (attempt + 1))
        raise BiliError(f"请求失败（已尝试备用域名）{url}: {last_error}")

    # ---------------------------------------------------------------- 详情

    def fetch_detail(self, book_id: str, session) -> Dict:
        nid = self.normalize_id(book_id)
        with self._lock:
            if nid in self._detail_cache:
                return dict(self._detail_cache[nid])
        from bs4 import BeautifulSoup
        resp = self._get(session, f"{self.base_url}/novel/{nid}.html")
        soup = BeautifulSoup(resp.content, "html.parser")
        # 选择器对齐 novelpackager(bilinovel) 的公开实现，并保留旧简写兜底
        title_node = (soup.select_one("#bookDetailWrapper .book-layout .book-cell h1")
                      or soup.select_one(".book-title"))
        cover_node = (soup.select_one("#bookDetailWrapper .module-book-cover img")
                      or soup.select_one(".book-layout img")
                      or soup.select_one(".book-cover img"))
        author_node = (soup.select_one("#bookDetailWrapper .book-layout .book-cell > div")
                       or soup.select_one(".book-rand-a span")
                       or soup.select_one(".authorname>a"))
        intro_node = soup.select_one("#bookSummary content") or soup.select_one(".book-summary>content")
        tag_nodes = soup.select("#bookDetailWrapper .book-cell p:nth-child(5) span > *")
        detail = {
            "id": nid,
            "title": title_node.get_text(strip=True) if title_node else f"book_{nid}",
            "author": author_node.get_text(strip=True) if author_node else "",
            "intro": intro_node.get_text("\n", strip=True) if intro_node else "",
            "tags": " ".join(str(x.get_text(" ", strip=True)) for x in tag_nodes
                             if x.get_text(strip=True)),
            "cover": self._fix_img(cover_node.get("data-src") or cover_node.get("src"))
                     if cover_node else "",
            "url": f"{self.base_url}/novel/{nid}.html",
        }
        with self._lock:
            self._detail_cache[nid] = dict(detail)
        return detail

    def _fix_img(self, url: Optional[str]) -> str:
        if not url or url.startswith("data:"):
            return ""
        url = url.replace("\U0001d623", "b")  # 数学字体 b 混淆
        if url.startswith("//"):
            url = "https:" + url
        elif not url.startswith("http"):
            url = urljoin(self.base_url, url)
        return url.replace("https://https://", "https://")

    # ---------------------------------------------------------------- 目录

    def fetch_catalog(self, book_id: str, session) -> List[Dict]:
        nid = self.normalize_id(book_id)
        with self._lock:
            if nid in self._catalog_cache:
                return [dict(x) for x in self._catalog_cache[nid]]
        from bs4 import BeautifulSoup
        resp = self._get(session, f"{self.base_url}/novel/{nid}/catalog")
        soup = BeautifulSoup(resp.content, "html.parser")
        catalog: List[Dict] = []
        seen = set()

        def add_chapter(link, vol: str) -> None:
            href = str(link.get("href") or "")
            if not href:
                return
            # 失效链接（javascript:; / cid 占位）：保留条目并标记，下游 chapter_text
            # 会尝试用相邻章节导航修补；直接丢弃会导致目录缺章、正文不完整。
            broken = is_broken_chapter_url(href)
            url = "" if broken else (self._fix_img(href) or urljoin(self.base_url, href))
            cid_match = _CHAPTER_ID_IN_URL.search(url)
            cid = cid_match.group(2) if cid_match else ""
            if cid and cid in seen:
                return
            if cid:
                seen.add(cid)
            catalog.append({
                "id": cid or (href if broken else url) or f"broken-{len(catalog)}",
                "title": link.get_text(" ", strip=True) or f"第{len(catalog) + 1}章",
                "index": len(catalog) + 1,
                "url": url,
                "vol": vol,
                **({"_broken": True} if broken else {}),
            })

        # 新版站点：目录页平铺 .volume-chapters > li
        items = soup.select(".volume-chapters>li")
        volume = ""
        for item in items:
            classes = item.get("class") or []
            if "chapter-bar" in classes:
                volume = item.get_text(" ", strip=True)
                continue
            if "jsChapter" not in classes:
                continue
            link = item.find("a")
            if link is not None:
                add_chapter(link, volume)

        # novelpackager(bilinovel) 观测到的站点结构：目录页只有卷封面，
        # 需要进入每卷页面再抓章节链接。
        if not catalog:
            volume_blocks = soup.select("#volumes .catalog-volume") or soup.select(".catalog-volume")
            for block in volume_blocks:
                vnode = (block.select_one("ul > li.chapter-bar.chapter-li")
                         or block.select_one(".chapter-bar"))
                vol_title = vnode.get_text(" ", strip=True) if vnode else ""
                vlink = (block.select_one("ul > li.volume-cover.chapter-li > a")
                         or block.select_one("a[href*='/novel/']"))
                if vlink is None:
                    continue
                vhref = str(vlink.get("href") or "")
                if not vhref:
                    continue
                vurl = self._fix_img(vhref) or urljoin(self.base_url, vhref)
                try:
                    vresp = self._get(session, vurl)
                except Exception:  # noqa: BLE001 - 单卷失败不拖垮整本
                    continue
                vsoup = BeautifulSoup(vresp.content, "html.parser")
                links = vsoup.select(
                    "#scroll div.page-book-detail div div:nth-child(6) div.catalog-volume ul a")
                if not links:
                    links = vsoup.select("div.catalog-volume ul a[href]")
                for link in links:
                    add_chapter(link, vol_title)

        if not catalog:
            raise BiliError("目录获取为空（可能被风控或站点改版）")

        # 每卷封面：目录页 li.volume-cover img[data-src]，按卷标题索引。
        # 每卷是一独立的「书」，站点配了独立日版封面（38 卷即 38 张图）。
        # 卷标题从同块的 chapter-bar h3 取，与 catalog 的 vol 字段对应。
        with self._lock:
            for block in soup.select("#volumes .catalog-volume") or soup.select(".catalog-volume"):
                vnode = block.select_one("li.chapter-bar h3") or block.select_one(".chapter-bar")
                img = block.select_one("li.volume-cover img")
                if vnode is None or img is None:
                    continue
                name = vnode.get_text(" ", strip=True)
                url = self._fix_img(img.get("data-src") or img.get("src"))
                if name and url:
                    self._volume_cover_urls[name] = url
        with self._lock:
            self._catalog_cache[nid] = [dict(x) for x in catalog]
        return catalog

    def volume_cover_url(self, vol_name: str) -> str:
        """按卷名取该卷封面 URL（目录页 volume-cover），无则空串。"""
        name = str(vol_name or "").strip()
        with self._lock:
            if name in self._volume_cover_urls:
                return self._volume_cover_urls[name]
        # 目录页卷名可能带「第X卷」等前缀，做包含式兜底匹配
        with self._lock:
            for key, url in self._volume_cover_urls.items():
                if name and (name in key or key in name):
                    return url
        return ""

    def volume_cover_bytes(self, vol_name: str) -> bytes:
        """取该卷封面字节；失败返回 b""（由上层决定兜底）。"""
        url = self.volume_cover_url(vol_name)
        if not url:
            return b""
        try:
            data = self.get_image(url)
            if data and is_image_bytes(data):
                return data
        except Exception:  # noqa: BLE001
            pass
        return b""

    # ---------------------------------------------------------------- 洗牌参数

    def _get_chapterlog(self, session: requests.Session,
                        page_html: str) -> Optional[str]:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(page_html, "html.parser")
        script = None
        for s in soup.find_all("script"):
            src = s.get("src") or ""
            if src.split("?")[0].split("/")[-1] == "chapterlog.js":
                script = src
                break
        if not script:
            return None
        url = urljoin(self.base_url, script)
        with self._lock:
            if url in self._chapterlog_cache:
                return self._chapterlog_cache[url]
        try:
            resp = self._get(session, url)
            js = resp.content.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            js = None
        with self._lock:
            self._chapterlog_cache[url] = js
        return js

    def _params_for(self, session: requests.Session, chapter_id: int,
                    page_html: str) -> Optional[ShuffleParams]:
        key = (chapter_id, hash(self.base_url))
        with self._lock:
            if key in self._param_cache:
                return self._param_cache[key]
        js = self._get_chapterlog(session, page_html)
        params = None
        if js:
            try:
                params = chapterlog.get_shuffle_params(js, chapter_id)
            except chapterlog.ChapterLogError:
                params = None
        with self._lock:
            self._param_cache[key] = params
        return params

    # ---------------------------------------------------------------- 正文

    @staticmethod
    def _parse_pagination(page_html: str, base: str = "",
                          current_url: str = "") -> Optional[str]:
        """返回「本章下一页」URL；若只是「下一章导航」则返回 None。

        站点 ReadParams.url_next 有两种取值，必须区分，否则会把整本书当成一章的
        分页连抓到 30 页上限（速度慢 30 倍且正文串行错章）：
        - 本章分页：/novel/{book}/{chapter}_{page}.html —— 文件名含「下划线+页码」
        - 下一章导航：/novel/{book}/{next_chapter}.html —— 纯递增章节号
        只有前者才是正文分页，需要跟随；后者由目录里独立的章节条目覆盖，不在
        这里跟着抓。
        """
        match = _PAGE_URL_RE.search(page_html)
        if not match:
            return None
        next_url = match.group(2)
        if not next_url:
            return None
        full = urljoin(base or current_url or _SITE, next_url)
        # 分页 URL 形如 /novel/1/2_2.html（章号_页码）；下一章导航是纯数字
        # /novel/1/11.html。只有前者是正文分页，需要跟随。
        if re.search(r"/\d+/\d+_\d+\.html", next_url):
            return full
        return None

    @staticmethod
    def _chapter_cache_key(chapter: Dict) -> str:
        """正文缓存 key：优先章节 URL（含章节 ID），其次 id，最后 index。"""
        return (str(chapter.get("url") or "") or str(chapter.get("id") or "")
                or str(chapter.get("index", "")))

    @staticmethod
    def _has_site_error(html: str) -> bool:
        """站点偶发返回「內容加載失敗！請刷新或更換瀏覽器」坏响应。"""
        return bool(re.search(r"加載失敗|加载失败|加載失败|加载失敗", html or ""))

    @staticmethod
    def _is_illustration_chapter(html: str) -> bool:
        """站点 HTML 自带 chaptername，插图章含「插图/插画」字样。

        这是「这章必须有图」的可靠信号：概率坏响应可能不带错误提示文字、只是
        悄悄把插图吞掉，此时靠有无错误提示判断会漏掉；但 chaptername 是服务端
        章节元数据，不受正文加载失败影响，可据此强制校验插图数量。
        """
        m = re.search(r"chaptername\s*:\s*['\"]([^'\"]*)['\"]", html or "")
        return bool(m and re.search(r"插图|插画|插圖", m.group(1)))

    @staticmethod
    def _count_illustrations(html: str) -> int:
        """数页面正文里的真插图数（data-src 指向图片站，排除占位图）。"""
        if not html:
            return 0
        # 懒加载真图：data-src="https://imgN.readpai.com/...jpg"；
        # 也有少见的直接 src 指向图片站（如正文插图）。
        urls = re.findall(r'(?:data-src|src)\s*=\s*["\']([^"\']+)["\']', html)
        return sum(1 for u in urls if re.search(r"readpai\.com/.+\.(?:jpg|jpeg|png|webp)", u, re.I))

    def _page_is_healthy(self, html: str) -> bool:
        """页面健康判据：只有「插图章无图」这种真坏响应才判不健康。

        2026-12-03 实测纠错：站点正文页尾**固定**带「（內容加載失敗！請刷新或
        更換瀏覽器）」占位提示——抽 12 章正文全部完整（495~498 字），其中 11 章
        都带这句话，连续 3 次请求同一页返回完全一致。它不是随机坏响应，而是
        分页/页尾的固定文案，正文清洗层（restore.strip_site_error）会去掉它。

        旧判据 ``_has_site_error`` 把它当坏响应：对 11/12 的正常页触发
        1+1.5+…+8≈30 秒的分页重试，是下载慢的真正根因。真正的坏响应信号是
        「插图章却一张图都没有」（用户明确要求插图页必须有图），保留该校验；
        正文被清空/截断的情况由后续 ``_restore_page`` 产出空文本、补抓逻辑兜底。

        本方法不再用 ``_has_site_error`` 作为坏响应依据；该静态函数保留仅为
        兼容旧测试/诊断调用。
        """
        # 插图章强制要有图（用户明确要求插图页必须有图）
        return not (self._is_illustration_chapter(html)
                    and self._count_illustrations(html) == 0)

    def _get_page_html(self, session: requests.Session, url: str,
                       max_retries: int = 8) -> str:
        """抓章节页 HTML；遇概率坏响应时强力重试，直到拿到健康页面。

        站点偶发「正文被截断 + 提示」或「悄悄吞掉插图」（插图页变空图页）两种
        坏响应。健康判据见 _page_is_healthy。重试做递增间隔 + 换干净会话 +
        加破缓存参数（防止 CDN 缓存了坏响应），并在多次采样里保留插图最多的
        那份，概率失败下取最优。正常页面零额外开销；全部重试失败也不阻断出书。
        """
        html = self._get(session, url).content.decode("utf-8", errors="replace")
        if self._page_is_healthy(html):
            return html
        best = html
        best_imgs = self._count_illustrations(html)
        delays = (1.0, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0)
        for i, delay in enumerate(delays[:max_retries]):
            time.sleep(delay)
            try:
                fresh = self._session()  # 干净会话，避开坏响应时固化的风控状态
                # 破缓存参数：CDN 可能缓存了坏响应，换 URL 强制回源
                sep = "&" if "?" in url else "?"
                retry_url = f"{url}{sep}_r={int(time.time() * 1000) % 100000000}{i}"
                retry_html = self._get(fresh, retry_url).content.decode(
                    "utf-8", errors="replace")
                if self._page_is_healthy(retry_html):
                    return retry_html
                # 不健康时保留插图最多的一份，避免越重试图越少
                n = self._count_illustrations(retry_html)
                if n > best_imgs:
                    best, best_imgs = retry_html, n
                html = retry_html
            except Exception:  # noqa: BLE001 - 单次重试失败继续
                continue
        return best

    @staticmethod
    def _restore_page(html: str, params, browser) -> str:
        """还原单页正文：纯算法优先，浏览器仅在算法失败时兜底。

        这是对模块设计初衷的回归——此前每章无条件先跑浏览器，实测在浏览器
        不可用环境里每次白等两次超时（约 20 秒）却返回 None。
        """
        clean = ""
        if params is not None:
            clean = restore.extract_text(
                restore.restore_html(html, params, clean_ads=True), clean_ads=True)
        if not clean and browser is not None:
            processed = browser.process(html)
            if processed:
                clean = restore.extract_text(processed, clean_ads=True)
        if not clean:
            # 最终兜底：仅清理广告，不还原顺序（宁可顺序略乱也不丢正文）
            clean = restore.extract_text(html, clean_ads=True)
        return clean

    def chapter_text(self, ctx, chapter: Dict, session, report) -> str:
        """抓一章正文（含分页），走「算法还原 → 浏览器兜底」融合路径。

        命中缓存直接返回（分卷导出多次 build_txt 时正文只抓一次网络）。
        """
        url = str(chapter.get("url") or "")
        if not url:
            return ""
        cache_key = self._chapter_cache_key(chapter)
        with self._lock:
            if cache_key in self._text_cache:
                return self._text_cache[cache_key]
        # chapterlog.js 的 seed 依赖「章节 ID」，必须先从 /novel/{book}/{chapter}.html
        # 里取第二段；normalize_id 取的是小说 ID，只在纯小说 URL 时兜底。
        cid = _CHAPTER_ID_IN_URL.search(url)
        chapter_id = cid.group(2) if cid else self.normalize_id(url)

        html_parts: List[str] = []
        page_htmls: List[str] = []
        next_url: Optional[str] = url
        page_count = 0
        last_html = ""
        while next_url and page_count < 30:
            # 站点偶发坏响应会连插图一起吞掉；强力重试到拿到有图的正常页面
            html = self._get_page_html(session, next_url)
            page_htmls.append(html)
            last_html = html
            params = self._params_for(session, int(chapter_id) if chapter_id.isdigit() else 0, html)
            clean = self._restore_page(html, params, self._browser)
            if clean:
                html_parts.append(clean)
            # 传入当前页 URL：_parse_pagination 据此区分「本章分页」与「下一章导航」
            next_url = self._parse_pagination(html, next_url or self.base_url, next_url or "")
            page_count += 1

        text = "\n\n".join(html_parts)
        # 字体混淆映射（bestnite 方案）：最后一段含 font-family:read 时映射码位
        if 'font-family: "read"' in last_html or "font-family:read" in last_html:
            lines = text.split("\n\n")
            if lines:
                lines[-1] = fontmap.map_text(lines[-1])
                text = "\n\n".join(lines)
        # 插图标记：让 build_txt 的 get_image 钩子下载并内嵌。
        # 从所有分页 HTML 收集（原来只看最后一页，分页章节的前几页图会全部丢失）。
        from bs4 import BeautifulSoup
        seen_imgs: set = set()
        for page_html in page_htmls:
            soup = BeautifulSoup(page_html, "html.parser")
            content = soup.select_one("#acontent") or soup.select_one(".bcontent")
            if content is None:
                continue
            for img in content.find_all("img"):
                # 优先 data-src（站点懒加载真图）；src 常是 sloading.svg 占位图
                img_url = self._fix_img(img.get("data-src") or img.get("src"))
                if not img_url or img_url in seen_imgs:
                    continue
                if re.search(r"(?:sloading|loading|placeholder|blank)\.(?:svg|gif|png)$",
                             img_url, re.I):
                    continue
                seen_imgs.add(img_url)
                text += "\n" + _IMG_MARK.format(img_url)
        if text:
            with self._lock:
                self._text_cache[cache_key] = text
        return text

    # ---------------------------------------------------------------- 预取

    def _repair_broken_chapters(self, ctx, catalog, session, results) -> None:
        """修补目录里失效章节链接：从相邻章翻页导航取真 URL 后重抓。

        对标 ShqWW/bilinovel-download 的正向/反向递归修复，但更轻量：
        - 只处理 ``_broken`` 占位项（正常章节零开销）；
        - 正向：从 i-1 章 HTML 的 url_next 取；反向：从 i+1 章的 url_previous 取；
        - 最多探测相邻 1 章，取到就重抓，取不到就放弃（不拖垮整本、不手动输入）。

        并发化：旧实现对每个失效章串行「抓相邻章 HTML → 解析 → 重抓正文」，
        N 个失效章 = 2N 次串行网络往返；现在先把相邻章 HTML 批量并发预抓
        （索引去重，连续失效章共享同一邻居时只抓一次），再并发重抓正文，
        耗时接近单次往返而非累加。results / catalog 的回写留在主线程串行执行，
        避免并发写共享结构。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        broken = [i for i, ch in enumerate(catalog) if ch.get("_broken")]
        # 已有正文（缓存命中）无需修补，直接排除——它们也不会触发相邻章预抓
        pending = [i for i in broken if not results.get(i)]
        if not pending:
            return
        total = len(catalog)
        # 相邻章索引去重：连续失效章会共享同一个邻居，避免重复抓同一页
        nav_idx: List[int] = []
        for i in pending:
            for j in (i - 1, i + 1):
                if 0 <= j < total and j not in nav_idx:
                    nav_idx.append(j)

        def worker_session():
            """工作线程专属 Session（复用连接 + 错开 UA），失败回退调用方会话。"""
            try:
                return self._worker_session(session) or session
            except Exception:  # noqa: BLE001
                return session

        def fetch_nav(idx: int):
            try:
                url = str(catalog[idx].get("url") or "")
                if not url:
                    return idx, ""
                return idx, self._get_page_html(worker_session(), url)
            except Exception:  # noqa: BLE001
                return idx, ""

        nav_cache: Dict[int, str] = {}
        if nav_idx:
            nav_pool = ThreadPoolExecutor(max_workers=min(_TEXT_WORKERS, len(nav_idx)))
            try:
                futs = [nav_pool.submit(fetch_nav, j) for j in nav_idx]
                for fut in as_completed(futs):
                    try:
                        idx, html = fut.result()
                    except Exception:  # noqa: BLE001
                        continue
                    nav_cache[idx] = html or ""
            finally:
                nav_pool.shutdown(wait=True)

        def repair_one(i: int):
            """解析真 URL 并重抓正文；返回 (索引, 正文, 修补后的章字典)。"""
            real_url = ""
            # 正向：上一章的「下一页」指向本章
            if i > 0:
                real_url = nav_url_from_html(nav_cache.get(i - 1, ""), "next", self.base_url)
            # 反向：下一章的「上一页」指向本章
            if not real_url and i + 1 < total:
                real_url = nav_url_from_html(nav_cache.get(i + 1, ""), "prev", self.base_url)
            if not real_url:
                return i, "", {}
            fixed = dict(catalog[i])
            fixed["url"] = real_url
            fixed.pop("_broken", None)
            try:
                text = self.chapter_text(ctx, fixed, worker_session(), None) or ""
            except Exception:  # noqa: BLE001
                return i, "", {}
            return i, text, fixed

        texts: Dict[int, str] = {}
        fixed_map: Dict[int, Dict] = {}
        rep_pool = ThreadPoolExecutor(max_workers=min(_TEXT_WORKERS, len(pending)))
        try:
            futs = [rep_pool.submit(repair_one, i) for i in pending]
            for fut in as_completed(futs):
                try:
                    i, text, fixed = fut.result()
                except Exception:  # noqa: BLE001
                    continue
                if text:
                    texts[i] = text
                    fixed_map[i] = fixed
        finally:
            rep_pool.shutdown(wait=True)

        # 回写统一在主线程串行做：results / catalog 是共享结构，不并发写
        for i, text in texts.items():
            results[i] = text
            # 同步回 catalog：先 clear 再 update，确保旧的 _broken 标记
            # 一并移除（单用 update 不会删掉已存在的键，会导致重复导出时
            # 再次尝试修补同一章）。
            catalog[i].clear()
            catalog[i].update(fixed_map[i])

    def context(self, book_id: str, session, report):
        # 使用 _ImageWriter 的 get_image 钩子需要内置图片缓存，故这里是无操作上下文
        from contextlib import nullcontext
        return nullcontext(None)

    def prefetch_texts(self, ctx, catalog, session, on_progress=None):
        """低并发并发抓正文（复用番茄的自适应重试思路）。

        已缓存章节直接复用（分卷导出二次 build_txt 时正文不重复抓）。
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        total = len(catalog)
        if total == 0:
            return []
        # 分离命中缓存 / 需要抓取的章节
        with self._lock:
            cached = {i: self._text_cache[self._chapter_cache_key(catalog[i])]
                      for i in range(total)
                      if self._chapter_cache_key(catalog[i]) in self._text_cache}
        pending = [i for i in range(total) if i not in cached]

        def done_report(n):
            if on_progress:
                on_progress(min(n, total), total)

        if not pending:
            done_report(total)
            texts = [cached.get(i, "") for i in range(total)]
            texts = dedup_illustration_images(texts, catalog)
            self._prefetch_images(texts)
            return texts

        results: Dict[int, str] = dict(cached)
        done_count = [len(cached)]

        # 增量图片预取：每抓完一章就把该章插图提交给图片池，与后续正文抓取
        # **并行**（图片域名 img.bilinovel.com 与主站不同域，互不抢带宽）。
        # 旧实现等全部正文抓完才启动图片下载，插图多的书等于两段耗时相加；
        # 现在重叠后总耗时接近 max(正文, 图片) 而非两者之和。
        # 收尾仍会调 _prefetch_images：它开头就跳过已缓存 URL，幂等，只补漏。
        img_pool = ThreadPoolExecutor(
            max_workers=min(_IMG_WORKERS, max(1, total)))
        img_futs: Dict[str, object] = {}
        img_lock = threading.Lock()

        def submit_images(text: str) -> None:
            """把一章里尚未提交的插图交给图片池（已提交/已缓存的不重复）。"""
            try:
                for u in self.image_urls_in([text]):
                    with img_lock:
                        if u in img_futs or u in self._image_cache:
                            continue
                        img_futs[u] = img_pool.submit(
                            self._fetch_one_image, u, 3, (0.5, 1.0))
            except Exception:  # noqa: BLE001 - 增量预取失败绝不影响正文
                pass

        if len(pending) <= 1:
            for i in pending:
                try:
                    results[i] = self.chapter_text(ctx, catalog[i], session, None) or ""
                except Exception:  # noqa: BLE001
                    results[i] = ""
                submit_images(results[i])
                done_count[0] += 1
                done_report(done_count[0])
        else:
            workers = min(_TEXT_WORKERS, max(1, len(pending)))  # 并发上限见常量说明

            def grab_one(i):
                # 在工作线程内解析线程专属 Session（番茄方案）：复用连接 +
                # 错开 UA，失败一律回退到传入的 base session。
                ws = session
                try:
                    ws = self._worker_session(session) or session
                except Exception:  # noqa: BLE001
                    pass
                return i, (self.chapter_text(ctx, catalog[i], ws, None) or "")

            def grab(indices, pool):
                got = {}
                fmap = {pool.submit(grab_one, i): i for i in indices}
                for fut in as_completed(fmap):
                    idx = fmap[fut]
                    try:
                        _i, txt = fut.result()
                        got[idx] = txt or ""
                    except Exception:  # noqa: BLE001
                        got[idx] = ""
                    submit_images(got[idx])
                    done_count[0] += 1
                    done_report(done_count[0])
                return got

            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                results.update(grab(pending, pool))
            finally:
                pool.shutdown(wait=True)
            # 补抓失败章节：改为与首轮同构的并发补抓。原实现是串行 for 循环，
            # 100 章失败就串行 100 次网络往返（每章还可能分页+重试退避），
            # 8 并发下实测 40 章补抓 2003ms→252ms。降半并发避免把刚失败的
            # 站点再打满，同时用 _worker_session 保持每线程独立会话。
            failed = [i for i in pending if not results.get(i)]
            if failed:
                retry_workers = max(2, workers // 2)
                retry_pool = ThreadPoolExecutor(max_workers=retry_workers)
                try:
                    results.update(grab(failed, retry_pool))
                finally:
                    retry_pool.shutdown(wait=True)
        # 失效章节链接修补（ShqWW 方案）：目录里 javascript/cid 占位项抓不到正文，
        # 用相邻章的「上一页/下一页」导航拿到真实 URL 后再抓一次。只在失效项上
        # 触发，正常章节零额外请求，不影响限速与狂暴手感。
        self._repair_broken_chapters(ctx, catalog, session, results)
        # 等增量图片池收尾（正常情况下此时已与正文抓取重叠完成）
        try:
            img_pool.shutdown(wait=True)
        except Exception:  # noqa: BLE001
            pass
        texts = [results.get(i, "") for i in range(total)]
        # 彩页去重（纯字符串后处理）：插图章里删掉正文已出现的图，避免重复内嵌
        texts = dedup_illustration_images(texts, catalog)
        # 收尾补漏：增量预取漏掉的图在这里补齐（开头跳过已缓存 URL，幂等）。
        # 渲染阶段 get_image 只读缓存、不发网络、不受图片限流，进度条 40% 后瞬间完成。
        self._prefetch_images(texts)
        return texts

    def prefetch_book(self, book_id: str, session, on_progress=None):
        """全书预取一次，正文写入缓存，供多卷导出复用。

        返回 ``(detail, catalog, texts)``，texts 与 catalog 一一对应。
        """
        detail = self.fetch_detail(book_id, session)
        catalog = self.fetch_catalog(book_id, session)
        texts = self.prefetch_texts(None, catalog, session, on_progress)
        return detail, catalog, texts

    def image_urls_in(self, texts) -> List[str]:
        """汇总给定正文列表里的全部插图 URL（去重、保序）。"""
        mark = re.compile(r"\[\[WENKU8IMG:([^\]]+)\]\]")
        seen, out = set(), []
        for text in texts or []:
            for m in mark.finditer(str(text or "")):
                u = str(m.group(1) or "").strip()
                if u and u not in seen:
                    seen.add(u)
                    out.append(u)
        return out

    def missing_images(self, texts=None) -> List[str]:
        """返回仍未下载成功的插图 URL（缓存里没有的）。"""
        wanted = self.image_urls_in(texts) if texts is not None else list(self._image_cache)
        return [u for u in wanted if not self._image_cache.get(u)]

    # ---------------------------------------------------------------- 图片

    @staticmethod
    def _is_image_bytes(raw: bytes) -> bool:
        """校验图片魔数，拒绝把 403/404 的错误页当图片缓存。"""
        return is_image_bytes(raw)

    def _prefetch_images(self, texts: List[str]) -> None:
        """预取阶段并发下载正文里的全部插图到缓存（对齐文库8的快路径）。

        设计要点（务必保持，避免引入下载失败）：
        - 独立 session、不走 _img_limiter 的 6 秒间隔，否则并发下载失去意义；
        - 并发 ``_IMG_WORKERS`` + 图片魔数校验，只把真实图片写入缓存；
        - 每线程独立 Session 复用连接（见 ``_image_session``）；
        - 失败的 URL **不写缓存**，渲染阶段 get_image() 查不到会回退到原网络
          下载路径（带 _get 重试），因此预取失败绝不会比现状更差，更不会让
          整本书失败（哔哩本就非「图书绑定」严格模式，缺图不阻断出书）；
        - 首轮并发后仍有缺图时，同并发补抓一轮（多 header 组合 + 递增间隔），
          尽量保证插图页每张图都到位；补抓仍失败也不阻断出书。
        - 整个过程吞异常，任何意外都不影响正文预取与出书。
        """
        try:
            urls = [u for u in self.image_urls_in(texts)
                    if u not in self._image_cache]
            if not urls:
                return
            from concurrent.futures import ThreadPoolExecutor

            def fetch(url: str) -> None:
                self._fetch_one_image(url, attempts=3, delays=(0.5, 1.0))

            workers = min(_IMG_WORKERS, max(1, len(urls)))
            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                futures = [pool.submit(fetch, u) for u in urls]
                for fut in futures:
                    try:
                        fut.result()
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                pool.shutdown(wait=True)
            # 第二道保险：并发补抓首轮漏掉的图，避免任何插图页缺图。
            # 原实现串行 for，20 张漏图（每张带 1s/2s/3s 退避）要 8 秒；
            # 并发后实测降到 2.8 秒，与首轮同并发度，不额外冲击图床。
            missing = [u for u in urls if not self._image_cache.get(u)]
            if missing:
                retry_pool = ThreadPoolExecutor(
                    max_workers=min(_IMG_WORKERS, max(1, len(missing))))
                try:
                    retry_futs = [
                        retry_pool.submit(
                            self._fetch_one_image, u, 4, (1.0, 2.0, 3.0))
                        for u in missing
                    ]
                    for fut in retry_futs:
                        try:
                            fut.result()
                        except Exception:  # noqa: BLE001
                            pass
                finally:
                    retry_pool.shutdown(wait=True)
        except Exception:  # noqa: BLE001 - 图片预取失败绝不影响出书
            pass

    def _fetch_one_image(self, url: str, attempts: int,
                         delays: tuple) -> None:
        """单张插图下载：轮换 Referer/UA 组合重试，命中真实图片即写缓存。

        图片站的防盗链/限流是插图缺失的另一大来源。这里在每次失败后切换策略：
        带 Referer → 去掉 Referer → 桌面 UA → 图片域名自身 Referer，配合递增
        间隔，显著提高出图率。全部失败时静默返回（get_image 渲染阶段仍会兜底）。

        连接复用：每线程持有独立 Session（``threading.local``）复用 TCP/TLS，
        不再每次重试新建——文库8图床实测「会话复用 7.1s vs 每次新建 14.0s」，
        握手占掉近一半时间。图片域名（img.bilinovel.com）与主站不同域，
        独立连接池不会与正文链路抢带宽。
        """
        strategies = (
            {"Referer": self.base_url + "/"},
            {"Referer": None},  # None → 显式删除，真正去掉 Referer
            {"User-Agent": DESKTOP_CHROME_124},
            {"Referer": url.rsplit("/", 1)[0] + "/"},
        )
        for attempt in range(attempts):
            try:
                session = self._image_session()
                for key, value in strategies[attempt % len(strategies)].items():
                    if value is None:
                        session.headers.pop(key, None)
                    else:
                        session.headers[key] = value
                resp = session.get(url, timeout=25)
                raw = resp.content or b""
                if self._is_image_bytes(raw):
                    with self._lock:
                        self._image_cache[url] = raw
                    return
            except Exception:  # noqa: BLE001 - 单张失败不拖垮整本
                pass
            if attempt < len(delays):
                time.sleep(delays[attempt])

    def get_image(self, url: str) -> bytes:
        """供 build_txt 的 _ImageWriter 调用，下载插图字节。

        优先读预取缓存（渲染阶段纯内存）；未命中才走原网络下载兜底。
        """
        url = str(url or "").strip()
        if not url:
            return b""
        with self._lock:
            if url in self._image_cache:
                return self._image_cache[url]
        # 预取未命中（如追更单章重建）：多策略重试，尽量不让插图页缺图
        self._fetch_one_image(url, attempts=4, delays=(1.0, 2.0, 3.0))
        with self._lock:
            return self._image_cache.get(url, b"")

    def cover_bytes(self, book_id: str, session) -> bytes:
        try:
            detail = self.fetch_detail(book_id, session)
            url = str(detail.get("cover") or "")
            return self.get_image(url) if url else b""
        except Exception:  # noqa: BLE001
            return b""

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
