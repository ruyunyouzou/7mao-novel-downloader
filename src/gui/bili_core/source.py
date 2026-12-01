# -*- coding: utf-8 -*-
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
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests

try:
    from gui.qimao_core import BookSource
except ImportError:  # 顶层模块兜底
    from qimao_core import BookSource  # type: ignore

from . import chapterlog, restore, fontmap
from .browser import BrowserFallback
from .chapterlog import ShuffleParams

_SITE = "https://www.bilinovel.com"
_SITE_ALT = "https://www.bilinovel.net"
_UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36")

_ID_RE = re.compile(r"(?:linovelib\.com|bilinovel\.(?:com|net))/(?:novel|download)/(\d+)")
_CHAPTER_ID_IN_URL = re.compile(r"/novel/(\d+)/(\d+)\.html")
_PAGE_URL_RE = re.compile(r"url_previous:['\"]([^'\"]*)['\"],url_next:['\"]([^'\"]*)['\"]")
_IMG_MARK = "[[WENKU8IMG:{}]]"


class BiliError(Exception):
    """哔哩内核错误。"""


class BiliRateLimiter:
    """固定间隔限流（移植 packer 的 RateLimitInterceptor 固定间隔策略）。"""

    def __init__(self, times: int = 15, per_seconds: float = 60.0) -> None:
        self.gap = per_seconds / max(1, times)
        self._last = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self._last:
                remain = self.gap - (now - self._last)
                if remain > 0:
                    time.sleep(remain)
            self._last = time.monotonic()


class BiliBookSource(BookSource):
    """哔哩轻小说章节源。book_id 为小说 ID 或完整 URL。"""

    source_key = "bilinovel"
    name = "哔哩轻小说内核"

    def __init__(self, use_browser_fallback: bool = True,
                 browser_headless: bool = True) -> None:
        self.base_url = _SITE
        self._limiter = BiliRateLimiter(15, 60.0)
        self._img_limiter = BiliRateLimiter(10, 60.0)
        self._chapterlog_cache: Dict[str, Optional[str]] = {}
        self._param_cache: Dict[Tuple[int, int], Optional[ShuffleParams]] = {}
        self._detail_cache: Dict[str, Dict] = {}
        self._catalog_cache: Dict[str, List[Dict]] = {}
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

    def _get(self, session: requests.Session, url: str,
             image: bool = False, retries: int = 3) -> requests.Response:
        limiter = self._img_limiter if image else self._limiter
        last_error: Optional[Exception] = None
        for attempt in range(retries):
            limiter.wait()
            try:
                resp = session.get(url, timeout=30)
                if resp.status_code == 429:
                    raise BiliError("HTTP 429 Too Many Requests")
                resp.raise_for_status()
                return resp
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
        raise BiliError(f"请求失败 {url}: {last_error}")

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
        from bs4 import BeautifulSoup, Tag
        resp = self._get(session, f"{self.base_url}/novel/{nid}/catalog")
        soup = BeautifulSoup(resp.content, "html.parser")
        catalog: List[Dict] = []
        seen = set()

        def add_chapter(link, vol: str) -> None:
            href = str(link.get("href") or "")
            if not href or "javascript" in href.lower():
                return
            url = self._fix_img(href) or urljoin(self.base_url, href)
            cid_match = _CHAPTER_ID_IN_URL.search(url)
            cid = cid_match.group(2) if cid_match else ""
            if cid and cid in seen:
                return
            if cid:
                seen.add(cid)
            catalog.append({
                "id": cid or url,
                "title": link.get_text(" ", strip=True) or f"第{len(catalog) + 1}章",
                "index": len(catalog) + 1,
                "url": url,
                "vol": vol,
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
        with self._lock:
            self._catalog_cache[nid] = [dict(x) for x in catalog]
        return catalog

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
    def _parse_pagination(page_html: str) -> Optional[str]:
        match = _PAGE_URL_RE.search(page_html)
        if not match:
            return None
        next_url = match.group(2)
        return urljoin(_SITE, next_url) if next_url else None

    def chapter_text(self, ctx, chapter: Dict, session, report) -> str:
        """抓一章正文（含分页），走「算法还原 → 浏览器兜底」融合路径。"""
        url = str(chapter.get("url") or "")
        if not url:
            return ""
        # chapterlog.js 的 seed 依赖「章节 ID」，必须先从 /novel/{book}/{chapter}.html
        # 里取第二段；normalize_id 取的是小说 ID，只在纯小说 URL 时兜底。
        cid = _CHAPTER_ID_IN_URL.search(url)
        chapter_id = cid.group(2) if cid else self.normalize_id(url)

        html_parts: List[str] = []
        next_url: Optional[str] = url
        page_count = 0
        last_html = ""
        while next_url and page_count < 30:
            resp = self._get(session, next_url)
            html = resp.content.decode("utf-8", errors="replace")
            last_html = html
            params = self._params_for(session, int(chapter_id) if chapter_id.isdigit() else 0, html)
            processed: Optional[str] = None
            if self._browser is not None:
                processed = self._browser.process(html)
            if processed:
                # 浏览器已执行脚本清理隐藏元素，再做静态广告清理
                clean = restore.extract_text(processed, clean_ads=True)
            elif params is not None:
                # 纯算法：还原段落 + 清理广告/隐藏诱饵
                clean = restore.extract_text(
                    restore.restore_html(html, params, clean_ads=True), clean_ads=True)
            else:
                # 兜底兜底：仅清理广告，不还原顺序（宁可顺序略乱也不丢正文）
                clean = restore.extract_text(html, clean_ads=True)
            if clean:
                html_parts.append(clean)
            next_url = self._parse_pagination(html)
            page_count += 1

        text = "\n\n".join(html_parts)
        # 字体混淆映射（bestnite 方案）：最后一段含 font-family:read 时映射码位
        if 'font-family: "read"' in last_html or "font-family:read" in last_html:
            lines = text.split("\n\n")
            if lines:
                lines[-1] = fontmap.map_text(lines[-1])
                text = "\n\n".join(lines)
        # 插图标记：让 build_txt 的 get_image 钩子下载并内嵌
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(last_html, "html.parser")
        content = soup.select_one("#acontent") or soup.select_one(".bcontent")
        if content:
            for img in content.find_all("img"):
                img_url = self._fix_img(img.get("data-src") or img.get("src"))
                if img_url:
                    text += "\n" + _IMG_MARK.format(img_url)
        return text

    # ---------------------------------------------------------------- 预取

    def context(self, book_id: str, session, report):
        # 使用 _ImageWriter 的 get_image 钩子需要内置图片缓存，故这里是无操作上下文
        from contextlib import nullcontext
        return nullcontext(None)

    def prefetch_texts(self, ctx, catalog, session, on_progress=None):
        """低并发并发抓正文（复用番茄的自适应重试思路）。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        total = len(catalog)
        if total <= 1:
            values = [self.chapter_text(ctx, ch, session, None) for ch in catalog]
            if on_progress:
                on_progress(total, total)
            return values

        workers = min(4, max(1, total))  # 保守并发，配合 15/min 限流
        results: Dict[int, str] = {}
        done = [0]

        def grab(indices, pool):
            got = {}
            fmap = {pool.submit(self.chapter_text, ctx, catalog[i], session, None): i
                    for i in indices}
            for fut in as_completed(fmap):
                idx = fmap[fut]
                try:
                    got[idx] = fut.result() or ""
                except Exception:  # noqa: BLE001
                    got[idx] = ""
                done[0] += 1
                if on_progress:
                    on_progress(min(done[0], total), total)
            return got

        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            results.update(grab(range(total), pool))
        finally:
            pool.shutdown(wait=True)
        # 补抓失败章节
        failed = [i for i in range(total) if not results.get(i)]
        if failed:
            for i in failed:
                try:
                    results[i] = self.chapter_text(ctx, catalog[i], session, None) or ""
                except Exception:  # noqa: BLE001
                    results[i] = ""
        return [results.get(i, "") for i in range(total)]

    # ---------------------------------------------------------------- 图片

    def get_image(self, url: str) -> bytes:
        """供 build_txt 的 _ImageWriter 调用，下载插图字节。"""
        url = str(url or "").strip()
        if not url:
            return b""
        with self._lock:
            if url in self._image_cache:
                return self._image_cache[url]
        try:
            session = self._session()
            resp = self._get(session, url, image=True)
            data = resp.content
        except Exception:  # noqa: BLE001
            data = b""
        with self._lock:
            self._image_cache[url] = data
        return data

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
