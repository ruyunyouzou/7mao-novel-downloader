# -*- coding: utf-8 -*-
"""把阅读书源包装成宿主 BookSource，复用 build_txt 的全部导出能力。"""

from __future__ import annotations

import contextlib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import requests

try:
    from gui.qimao_core import BookSource
except ImportError:  # 顶层模块加载兜底
    from qimao_core import BookSource  # type: ignore

from .engine import RuleEngine, parse_request_url

# 进程级闸门：与成熟项目一致，所有书源请求共用，避免并发撞风控。
_SITE_GATE = threading.Semaphore(3)
_DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")


class LegadoBookSource(BookSource):
    """通用阅读书源章节源。

    ``source`` 为用户导入的一条阅读书源 dict；``book_url`` 在下载时由
    book_info['id'] 传入（阅读书源以 URL 作为书标识）。
    """

    source_key = "legado"
    name = "阅读书源内核"

    def __init__(self, source: Optional[Dict[str, Any]] = None) -> None:
        self.source = dict(source or {})
        self.engine = RuleEngine(self.source)
        self._detail_cache: Dict[str, Dict] = {}
        self._catalog_cache: Dict[str, List[Dict]] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 网络

    def _request(self, session: requests.Session, url: str,
                 opts: Optional[Dict[str, Any]] = None) -> str:
        opts = opts or {}
        headers = {"User-Agent": _DEFAULT_UA}
        headers.update(opts.get("headers") or {})
        method = str(opts.get("method") or "GET").upper()
        kwargs: Dict[str, Any] = {"headers": headers, "timeout": 20}
        if opts.get("body"):
            kwargs["data"] = opts["body"]
        last_error: Optional[Exception] = None
        for attempt in range(3):
            with _SITE_GATE:
                try:
                    resp = session.request(method, url, **kwargs)
                    resp.raise_for_status()
                    charset = str(opts.get("charset") or "").strip() or resp.encoding or "utf-8"
                    try:
                        return resp.content.decode(charset, errors="replace")
                    except LookupError:
                        return resp.content.decode("utf-8", errors="replace")
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
            if attempt < 2:
                time.sleep(0.6 * (2 ** attempt))
        raise RuntimeError(f"请求失败 {url}: {last_error}")

    # ---------------------------------------------------------------- 详情

    def fetch_detail(self, book_id: str, session) -> Dict:
        with self._lock:
            cached = self._detail_cache.get(book_id)
        if cached:
            return dict(cached)

        raw, opts = self.engine.detail_url(book_id)
        html = self._request(session, raw, opts)
        rules = self.source.get("ruleBookInfo") or {}
        base = str(self.source.get("bookSourceUrl") or "")
        detail: Dict[str, Any] = {
            "title": self.engine.eval_field(rules.get("name"), html) or "未知书名",
            "author": self.engine.eval_field(rules.get("author"), html),
            "intro": self.engine.eval_field(rules.get("intro"), html),
            "kind": self.engine.eval_field(rules.get("kind"), html),
            "cover": self.engine.eval_field(rules.get("coverUrl"), html),
            "tocUrl": book_id,
        }
        if detail["cover"] and not detail["cover"].startswith("http"):
            detail["cover"] = urljoin(base, detail["cover"])
        if detail["cover"]:
            detail["cover"] = re.sub(r"\.small\.webp$", "", detail["cover"])
        with self._lock:
            self._detail_cache[book_id] = dict(detail)
        return detail

    # ---------------------------------------------------------------- 目录

    def _list_nodes(self, rule: Any, content: Any) -> List[Any]:
        """列表规则支持 @ 链：先取外层列表，再逐段筛选。"""
        text = str(rule or "").strip()
        if "@" not in text:
            return self.engine.eval_nodes(text, content)
        segments = [s.strip() for s in text.split("@") if s.strip()]
        nodes = self.engine.eval_nodes(segments[0], content)
        for seg in segments[1:]:
            nxt: List[Any] = []
            for node in nodes:
                nxt.extend(self.engine.eval_nodes(seg, node))
            nodes = nxt
        return nodes

    def fetch_catalog(self, book_id: str, session) -> List[Dict]:
        with self._lock:
            cached = self._catalog_cache.get(book_id)
        if cached:
            return [dict(x) for x in cached]

        detail = self.fetch_detail(book_id, session)
        toc_url = self.engine.toc_url(detail, book_id)
        raw, opts = self.engine.detail_url(toc_url)
        html = self._request(session, raw, opts)
        rules = self.source.get("ruleToc") or {}
        nodes = self._list_nodes(rules.get("chapterList"), html)
        catalog: List[Dict] = []
        for i, node in enumerate(nodes, 1):
            name = self.engine.eval_field(rules.get("chapterName"), node)
            url = self.engine.eval_field(rules.get("chapterUrl"), node)
            if not url and hasattr(node, "get"):
                url = str(node.get("href") or "")
            if not url:
                continue
            if not url.startswith("http"):
                url = urljoin(raw, url)
            catalog.append({"id": url, "title": name or f"第{i}章", "index": i, "url": url})
        with self._lock:
            self._catalog_cache[book_id] = [dict(x) for x in catalog]
        return catalog

    # ---------------------------------------------------------------- 正文

    @contextlib.contextmanager
    def context(self, book_id: str, session, report):
        yield {"texts": []}

    def prefetch_texts(self, ctx, catalog, session, on_progress=None):
        """低并发并发抓正文；渲染阶段只读结果，不再发网络请求。"""
        rule = str((self.source.get("ruleContent") or {}).get("content") or "")
        if not rule:
            raise RuntimeError("该书源未配置正文规则（ruleContent.content）")

        results: List[str] = [""] * len(catalog)
        done = [0]
        total = len(catalog)

        def fetch(i: int, ch: Dict) -> None:
            raw, opts = self.engine.detail_url(str(ch.get("url") or ch.get("id") or ""))
            html = self._request(session, raw, opts)
            results[i] = self.engine.eval_field(rule, html, {"title": ch.get("title", "")})
            done[0] += 1
            if on_progress:
                on_progress(done[0], total)

        workers = min(3, max(1, total))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(fetch, i, ch) for i, ch in enumerate(catalog)]
            for fut in as_completed(futures):
                fut.result()  # 取消异常由 progress_cb 抛出，必须原样冒泡

        ctx["texts"] = results
        return results

    def chapter_text(self, ctx, chapter: Dict, session, report) -> str:
        texts = ctx.get("texts") or []
        idx = int(chapter.get("index", 0) or 0) - 1
        return texts[idx] if 0 <= idx < len(texts) else ""

    # ---------------------------------------------------------------- 封面

    def cover_bytes(self, book_id: str, session) -> bytes:
        """下载封面原图，交给 build_txt 作为整本封面。失败返回空。"""
        try:
            detail = self.fetch_detail(book_id, session)
            url = str(detail.get("cover") or "")
            if not url:
                return b""
            with _SITE_GATE:
                resp = session.get(url, headers={"User-Agent": _DEFAULT_UA}, timeout=15)
                resp.raise_for_status()
                return resp.content
        except Exception:  # noqa: BLE001
            return b""
