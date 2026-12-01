# -*- coding: utf-8 -*-
"""哔哩轻小说搜索内核。

站点搜索页：``https://www.bilinovel.com/search.html?searchkey={keyword}``

解析选择器来自 novelpackager(bilinovel) 的公开实现：
- 列表容器：``body > div.page.page-finish > div > div.module > ol``
- 单条链接：``a[href^="/novel/"]``
- 标题：``div.book-cell > div.book-title-x > h4``
- 作者：``div.book-cell > div.book-meta > div.book-meta-l > span``
- 简介：``div.book-cell > p``
- 标签：``div.book-cell > div.book-meta > div.book-meta-r > span > *``
- 下一页：``#pagelink > a.next``

返回结构与七猫/番茄搜索结果同构，供搜索卡片与详情面板直接使用。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

_SEARCH_URL = "https://www.bilinovel.com/search.html"
_NOVEL_RE = re.compile(r"/novel/(\d+)\.html")
_UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36")


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cookie": "night=0",
        "Referer": "https://www.bilinovel.com/",
    })
    return s


def _fix_img(url: str, base_url: str) -> str:
    text = str(url or "").strip()
    if not text or text.startswith("data:"):
        return ""
    text = text.replace("\U0001d623", "b")  # 与正文内核一致：数学字体 b 混淆
    if text.startswith("//"):
        return "https:" + text
    if not text.startswith("http"):
        return urljoin(base_url, text)
    return text.replace("https://https://", "https://")


def parse_search_html(html: str, base_url: str = _SEARCH_URL) -> Tuple[List[Dict[str, Any]], str]:
    """解析搜索页 HTML，返回 ``(结果列表, 下一页链接)``。"""
    soup = BeautifulSoup(html or "", "html.parser")

    # 命中 404 占位图：站点没有正常返回搜索页
    if soup.select_one('img[src="/404.png"]') is not None:
        return [], ""

    ol = soup.select_one("body > div.page.page-finish > div > div.module > ol")
    if ol is None:
        ol = soup.select_one("div.module > ol")
    nodes = ol.find_all("li", recursive=False) if ol is not None else []

    results: List[Dict[str, Any]] = []
    for li in nodes:
        a = li.find("a", href=_NOVEL_RE) or li.find("a")
        if a is None:
            continue
        href = str(a.get("href") or "")
        match = _NOVEL_RE.search(href)
        if not match:
            continue
        book_id = match.group(1)

        title_node = a.select_one("div.book-cell > div.book-title-x > h4")
        author_node = a.select_one("div.book-cell > div.book-meta > div.book-meta-l > span")
        desc_node = a.select_one("div.book-cell > p")
        tag_nodes = a.select("div.book-cell > div.book-meta > div.book-meta-r > span > *")
        cover_node = a.select_one("div.book-cover > img")

        title = title_node.get_text(" ", strip=True) if title_node else f"book_{book_id}"
        author = author_node.get_text(" ", strip=True) if author_node else ""
        intro = desc_node.get_text("\n", strip=True) if desc_node else ""
        tags = " ".join(x.get_text(" ", strip=True) for x in tag_nodes if x.get_text(strip=True))
        cover = ""
        if cover_node is not None:
            cover = _fix_img(cover_node.get("data-src") or cover_node.get("src") or "", base_url)

        results.append({
            "id": book_id,
            "title": title,
            "author": author or "未知作者",
            "words_num": "",
            "score": "",
            "cover": cover,
            "tags": tags,
            "intro": intro,
            "is_over": "完结" in tags,
            "sub_title": tags,
            "characters": "",
            "source": "bilinovel",
            "url": urljoin(base_url, href),
            "raw": {"href": href},
        })

    next_node = soup.select_one("#pagelink > a.next")
    next_url = ""
    if next_node is not None:
        href = str(next_node.get("href") or "").strip()
        if href and href != "#" and not href.lower().startswith("javascript"):
            next_url = urljoin(base_url, href)
    return results, next_url


def _detail_to_result(url: str, session: requests.Session) -> Dict[str, Any]:
    """搜索关键词恰好命中唯一本书时，站点会直接跳到详情页。"""
    from .source import BiliBookSource

    source = BiliBookSource(use_browser_fallback=False)
    detail = source.fetch_detail(url, session)
    book_id = source.normalize_id(url)
    tags = detail.get("tags") or ""
    return {
        "id": book_id,
        "title": detail.get("title") or f"book_{book_id}",
        "author": detail.get("author") or "未知作者",
        "words_num": detail.get("words_num") or "",
        "score": "",
        "cover": detail.get("cover") or "",
        "tags": tags,
        "intro": detail.get("intro") or "",
        "is_over": "完结" in str(tags),
        "sub_title": tags,
        "characters": "",
        "source": "bilinovel",
        "url": url,
        "raw": {},
    }


def search_bilinovel(keyword: str, page: int = 1, timeout: int = 20,
                     session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    """按关键词搜索哔哩轻小说，``page`` 从 1 开始。"""
    own_session = session is None
    sess = session or _session()
    target = max(1, int(page or 1))
    url = f"{_SEARCH_URL}?searchkey={quote(str(keyword or '').strip())}"
    visited = 0
    try:
        while url and visited < target and visited < 50:
            resp = sess.get(url, timeout=timeout, allow_redirects=True)
            resp.raise_for_status()
            final_url = str(resp.url or url)

            # 唯一命中时直接跳详情页
            if _NOVEL_RE.search(final_url):
                if visited == target - 1:
                    return [_detail_to_result(final_url, sess)]
                return []

            results, next_url = parse_search_html(resp.text, final_url)
            visited += 1
            if visited >= target:
                return results
            if not next_url:
                return []
            url = next_url
        return []
    finally:
        if own_session:
            sess.close()
