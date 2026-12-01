# -*- coding: utf-8 -*-
"""哔哩搜索「浏览器通道」的纯逻辑部分（不依赖 Qt，可离线单测）。

浏览器对话框负责让真人在内嵌 Chromium 里完成图片验证码；本模块提供：
1. 搜索 URL 构造；
2. 页面类型判定（结果页 / 验证码页 / 空搜索首页）；
3. 结果提取（复用 search.parse_search_html，保证与 requests 通道同构）。

这样 GUI 类只管浏览器交互，解析逻辑保持纯函数，便于回归测试。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple
from urllib.parse import quote, urlsplit

from .search import is_captcha_page, parse_search_html

_BASE = "https://www.bilinovel.net"


def build_search_url(base: str = _BASE, keyword: str = "", page: int = 1) -> str:
    """构造哔哩搜索页地址。

    ``searchkey`` 是站内搜索表单的真实参数名；``page`` 从 1 开始，1 时不带页码。
    """
    host = str(base or _BASE).rstrip("/")
    url = f"{host}/search.html?searchkey={quote(str(keyword or '').strip())}"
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


def page_number_from_url(url: str) -> int:
    """从 URL 的 ``page`` 查询参数解析当前页码，失败返回 1。"""
    from urllib.parse import parse_qs
    try:
        query = parse_qs(urlsplit(str(url or "")).query)
        return max(1, int(query.get("page", ["1"])[0]))
    except Exception:  # noqa: BLE001
        return 1


def extract_results(html: str, base_url: str) -> List[Dict[str, Any]]:
    """从结果页提取书目列表；非结果页返回空列表。"""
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


def is_verification_fresh(verified_at, now: float, ttl: float = 30 * 60) -> bool:
    """验证态是否仍在有效期内（默认 30 分钟）。"""
    try:
        return (float(now) - float(verified_at or 0)) < ttl
    except (TypeError, ValueError):
        return False
