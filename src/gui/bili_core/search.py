# -*- coding: utf-8 -*-
"""哔哩轻小说搜索内核。

站点搜索页：``https://www.bilinovel.net/search.html?searchkey={keyword}``

``www.bilinovel.com`` 在国内网络经常超时，因此这里不再写死单一域名，
而是按候选顺序逐个尝试（优先实测可达的 ``.net``），全部失败时抛出
带域名清单的中文错误，避免用户只看到一句 "Connection timed out"。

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
from urllib.parse import quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

# 候选域名：.net 实测可达；.com 常超时；linovelib 301 跳转到可用站点。
_SEARCH_URLS = (
    "https://www.bilinovel.net/search.html",
    "https://www.bilinovel.com/search.html",
    "https://www.linovelib.com/search.html",
)
_SEARCH_URL = _SEARCH_URLS[0]  # 兼容旧代码对该常量的引用
_NOVEL_RE = re.compile(r"/novel/(\d+)\.html")
_UA = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36")

# 搜索结果标题里，站点会把命中的关键词用 <em>/<b>/<span> 高亮标签包起来。
# BeautifulSoup 的 get_text(" ", strip=True) 会在每个高亮片段之间插入空格，
# 于是「从零开始」被拆成「从 零 开 始」或「从零开始 的异世界生活」。
# 这里把「汉字/日文假名之间的空格」清掉，恢复原始书名；中英/中数之间的空格保留。
_CJK = r"\u4e00-\u9fff\u3040-\u30ff"
_CJK_SPACE_RE = re.compile(rf"([{_CJK}])\s+(?=[{_CJK}])")
_WS_RE = re.compile(r"[ \t\f\v]+")


def clean_cjk_spacing(text: str) -> str:
    """清除 CJK 字符之间由高亮标签拼接产生的空格（纯函数，可离线测试）。"""
    s = str(text or "")
    # 反复替换直到稳定（处理「从 零 开 始」这类连续单字被拆开的情况）
    prev = None
    while prev != s:
        prev = s
        s = _CJK_SPACE_RE.sub(r"\1", s)
    # 合并残留的连续空白为单个空格，去掉首尾
    return _WS_RE.sub(" ", s).strip()


class BiliSearchError(RuntimeError):
    """哔哩搜索失败（所有候选域名均不可用等）。"""


class BiliCaptchaError(BiliSearchError):
    """站点要求图片验证码，程序化搜索无法自动通过。"""


def _session(referer: Optional[str] = None) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Cookie": "night=0",
        "Referer": referer or f"https://{urlsplit(_SEARCH_URLS[0]).netloc}/",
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


def is_captcha_page(html: str) -> bool:
    """识别站点的「搜索验证」页（图片验证码）。"""
    text = html or ""
    return ("search_challenge" in text and "验证码" in text) or \
        "<h1>搜索验证</h1>" in text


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
        # 作者节点：站点在 .book-author 里放了 <svg><title>作者</title></svg>，
        # 直接 get_text 会得到「作者 晓佳奈」。优先取内层 span.hot / span.authorname，
        # 拿干净的作者名；老模板没有内层 span 时再退回外层 span。
        author_node = (a.select_one("span.book-author span.hot")
                       or a.select_one("span.book-author span.authorname")
                       or a.select_one("div.book-meta-l span.hot")
                       or a.select_one("div.book-cell > div.book-meta > div.book-meta-l > span"))
        desc_node = a.select_one("div.book-cell > p")
        tag_nodes = a.select("div.book-cell > div.book-meta > div.book-meta-r > span > *")
        cover_node = a.select_one("div.book-cover > img")

        # 站点把搜索关键词包在高亮标签里，get_text(" ") 会在片段间插空格，
        # 导致「从零开始」显示成「从 零 开 始」。高亮标签边界本不该有空格，
        # 故用无分隔符拼接（保留节点内部真实空格），再兜底清理 CJK 间空格。
        title = (clean_cjk_spacing(title_node.get_text("", strip=False))
                 if title_node else f"book_{book_id}")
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


def _try_domains(keyword: str, timeout: int,
                 session: Optional[requests.Session],
                 search_type: str = "") -> Tuple[Optional[requests.Session],
                                                 Optional[requests.Response], str,
                                                 List[str], Optional[Exception]]:
    """依次尝试候选域名，返回首个可用响应。

    返回 ``(session, response, 首页 URL, 已尝试域名, 最后一次异常)``。
    """
    own = session is None
    sess: Optional[requests.Session] = session
    tried: List[str] = []
    last_error: Optional[Exception] = None
    kw = quote(str(keyword or "").strip())

    for search_url in _SEARCH_URLS:
        host = urlsplit(search_url).netloc
        tried.append(host)
        if sess is None:
            sess = _session(referer=f"https://{host}/")
        else:
            # 外部传入的 session：Referer 跟随当前域名，避免跨站校验失败
            sess.headers.update({"Referer": f"https://{host}/"})
        url = f"{search_url}?searchkey={kw}"
        mode = str(search_type or "").strip().lower()
        if mode in ("author", "book", "all"):
            url += f"&searchtype={mode}"
        try:
            resp = sess.get(url, timeout=timeout, allow_redirects=True)
            resp.raise_for_status()
            return sess, resp, str(resp.url or url), tried, None
        except Exception as exc:  # noqa: BLE001 - 逐域名兜底，记录最后错误
            last_error = exc
            # 失败域名不留 cookie / 连接池，换域名前重建 session
            if own and sess is not None:
                sess.close()
                sess = None
    return sess, None, "", tried, last_error


def search_bilinovel(keyword: str, page: int = 1, timeout: int = 20,
                     session: Optional[requests.Session] = None,
                     search_type: str = "") -> List[Dict[str, Any]]:
    """按关键词搜索哔哩轻小说，``page`` 从 1 开始。

    ``search_type`` 为站点表单的 ``searchtype``：``author`` 按作者、``book``
    按书名、``all`` 混合（默认）。首页请求按候选域名逐个兜底；翻页链接由
    ``parse_search_html`` 基于命中的域名生成。全部域名失败时抛出
    :class:`BiliSearchError`。
    """
    own_session = session is None
    target = max(1, int(page or 1))
    sess, resp, first_url, tried, last_error = _try_domains(
        keyword, timeout, session, search_type=search_type)

    if resp is None:
        detail = f"（最后错误：{last_error}）" if last_error is not None else ""
        raise BiliSearchError(
            "哔哩搜索失败：已尝试 " + " / ".join(tried)
            + "，均无法连接" + detail + "。请检查网络或稍后重试。"
        )

    # 站点对搜索加了图片验证码：能连通但返回的是验证页而非结果。
    # 明确提示用户，避免默默返回空列表让人误以为"没有这本书"。
    if is_captcha_page(resp.text):
        raise BiliCaptchaError(
            "哔哩站点当前要求图片验证码，自动搜索暂时无法通过。"
            "可在浏览器打开 https://www.bilinovel.net 手动搜索，"
            "或直接粘贴书籍链接用本软件下载。"
        )

    try:
        assert sess is not None
        visited = 0
        while resp is not None and visited < target and visited < 50:
            current_url = str(resp.url or first_url)
            # 唯一命中时站点会直接跳详情页
            if _NOVEL_RE.search(current_url):
                if visited == target - 1:
                    return [_detail_to_result(current_url, sess)]
                return []

            results, next_url = parse_search_html(resp.text, current_url)
            visited += 1
            if visited >= target:
                return results
            if not next_url:
                return []
            resp = sess.get(next_url, timeout=timeout, allow_redirects=True)
            resp.raise_for_status()
        return []
    finally:
        if own_session and sess is not None:
            sess.close()
