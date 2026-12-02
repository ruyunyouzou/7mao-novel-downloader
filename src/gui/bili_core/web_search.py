# -*- coding: utf-8 -*-
"""哔哩搜索「浏览器通道」的纯逻辑部分（不依赖 Qt，可离线单测）。

浏览器对话框负责让真人在内嵌 Chromium 里完成图片验证码；本模块提供：
1. 搜索 URL 构造；
2. 页面类型判定（结果页 / 验证码页 / 空搜索首页）；
3. 结果提取（复用 search.parse_search_html，保证与 requests 通道同构）。

这样 GUI 类只管浏览器交互，解析逻辑保持纯函数，便于回归测试。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import quote, urlsplit

from .search import clean_cjk_spacing, is_captcha_page, parse_search_html

_BASE = "https://www.bilinovel.net"

# 站点对「书名唯一命中」的搜索会直接 302 跳到详情页，而不是返回搜索列表页。
# 此时浏览器地址栏是 /novel/<id>.html，列表选择器自然解析不出结果，旧版因此
# 误报「未识别到搜索结果」。这里识别该 URL 并把详情页解析成单条书卡。
_DETAIL_RE = re.compile(r"/novel/(\d+)\.html")


def build_search_url(base: str = _BASE, keyword: str = "", page: int = 1,
                     search_type: str = "") -> str:
    """构造哔哩搜索页地址。

    ``searchkey`` 是站内搜索表单的真实参数名；``page`` 从 1 开始，1 时不带页码。
    ``search_type`` 是站点表单里的隐藏字段 ``searchtype``，实测取值：
    ``author``（按作者）、``book``（按书名）、``all``（混合，默认）。
    """
    host = str(base or _BASE).rstrip("/")
    url = f"{host}/search.html?searchkey={quote(str(keyword or '').strip())}"
    mode = str(search_type or "").strip().lower()
    if mode in ("author", "book", "all"):
        url += f"&searchtype={mode}"
    if max(1, int(page or 1)) > 1:
        url += f"&page={max(1, int(page or 1))}"
    return url


def is_result_page(html: str) -> bool:
    """是否是搜索结果页（而非验证码页 / 只有热门词的空搜索首页）。"""
    text = html or ""
    if is_captcha_page(text):
        return False
    # 结果列表容器 / 书目卡片是结果页的稳定特征
    return any(mark in text for mark in ("page-finish", "book-cell", "book-title-x"))


def is_detail_page_url(url: str) -> bool:
    """搜索是否被站点重定向到详情页（书名唯一命中时发生）。"""
    return _DETAIL_RE.search(str(url or "")) is not None


def extract_detail_result(html: str, url: str) -> List[Dict[str, Any]]:
    """把详情页解析成单条书卡，结构与列表搜索结果同构。

    选择器与 BiliBookSource.fetch_detail 保持一致（已用真实详情页验证标题 /
    作者 / 封面 / 简介均可正确取出），此处只做静态 HTML 解析、不发网络。
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    match = _DETAIL_RE.search(str(url or ""))
    if match is None:
        return []
    book_id = match.group(1)

    title_node = (soup.select_one("#bookDetailWrapper .book-layout .book-cell h1")
                  or soup.select_one(".book-title"))
    if title_node is None:
        return []
    author_node = (soup.select_one(".book-rand-a span")
                   or soup.select_one(".authorname>a")
                   or soup.select_one("#bookDetailWrapper .book-layout .book-cell > div"))
    cover_node = (soup.select_one("#bookDetailWrapper .module-book-cover img")
                  or soup.select_one(".book-layout img"))
    intro_node = soup.select_one("#bookSummary content") or soup.select_one(".book-summary>content")
    tag_nodes = soup.select("#bookDetailWrapper .book-cell p:nth-child(5) span > *")

    def _fix_cover(raw: str) -> str:
        text = str(raw or "").strip()
        if not text or text.startswith("data:"):
            return ""
        if text.startswith("//"):
            return "https:" + text
        if not text.startswith("http"):
            from urllib.parse import urljoin
            return urljoin(str(url or ""), text)
        return text.replace("https://https://", "https://")

    title = clean_cjk_spacing(title_node.get_text("", strip=False))
    author = author_node.get_text(" ", strip=True) if author_node else ""
    tags = " ".join(str(x.get_text(" ", strip=True)) for x in tag_nodes
                    if x.get_text(strip=True))
    cover = ""
    if cover_node is not None:
        cover = _fix_cover(cover_node.get("data-src") or cover_node.get("src") or "")
    return [{
        "id": book_id,
        "title": title,
        "author": author or "未知作者",
        "words_num": "",
        "score": "",
        "cover": cover,
        "tags": tags,
        "intro": intro_node.get_text("\n", strip=True) if intro_node else "",
        "is_over": "完结" in tags,
        "sub_title": tags,
        "characters": "",
        "source": "bilinovel",
        "url": str(url or ""),
        "raw": {},
    }]


def page_number_from_url(url: str) -> int:
    """从 URL 的 ``page`` 查询参数解析当前页码，失败返回 1。"""
    from urllib.parse import parse_qs
    try:
        query = parse_qs(urlsplit(str(url or "")).query)
        return max(1, int(query.get("page", ["1"])[0]))
    except Exception:  # noqa: BLE001
        return 1


def extract_results(html: str, base_url: str) -> List[Dict[str, Any]]:
    """从结果页提取书目列表；非结果页返回空列表。

    书目唯一命中时站点会跳到详情页（``/novel/<id>.html``），此时按详情页解析
    出单条书卡，避免误报「未识别到搜索结果」。
    """
    if is_detail_page_url(base_url):
        return extract_detail_result(html, base_url)
    if not is_result_page(html):
        return []
    results, _ = parse_search_html(html, base_url)
    return results


def next_page_url(html: str, base_url: str) -> str:
    """从结果页解析下一页链接（供对话框翻页按钮使用）。"""
    if not is_result_page(html):
        return ""
    _, nxt = parse_search_html(html, base_url)
    return nxt


def is_search_page(url: str) -> bool:
    """URL 是否指向哔哩搜索页（含结果页与验证码页）。"""
    return "/search.html" in str(url or "")


def throttle_wait_ms(elapsed: float, min_gap: float = 5.5) -> int:
    """距上次搜索还需等待多少毫秒（站点要求两次搜索间隔≥5秒）。

    ``elapsed`` 为距上次实际发请求的秒数；返回需要补足的等待毫秒数，0 表示
    可立即发起。GUI 侧据此用定时器延迟启动，避免切换搜书/搜作者时撞限流页。
    """
    try:
        return int(max(0.0, float(min_gap) - float(elapsed)) * 1000)
    except (TypeError, ValueError):
        return 0


def is_verification_fresh(verified_at, now: float, ttl: float = 30 * 60) -> bool:
    """验证态是否仍在有效期内（默认 30 分钟）。"""
    try:
        return (float(now) - float(verified_at or 0)) < ttl
    except (TypeError, ValueError):
        return False
