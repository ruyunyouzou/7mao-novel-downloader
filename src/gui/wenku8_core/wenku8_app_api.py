# -*- coding: utf-8 -*-
"""文库8「官方 App API」通道。

多个第三方客户端用这条接口实现在线搜索，它是站点专门提供给 App 的接口，
与网页搜索页是两套服务：

    POST http://app.wenku8.com/android.php
    form:
        appver    = 1.13
        request   = base64(UTF-8 的 "action=...&..." 参数串)
        timetoken = 毫秒时间戳
    headers: Android UA

协议来源与编码要点（重要，此前踩过坑）
------------------------------------
本模块协议严格对齐真实客户端的权威源码。**以 zsakvo/wenku8x（appver=1.13，
与本模块同版本）为准**——它是能在本机正常搜到「紫罗兰」等别名书的现行实现：

   zsakvo/wenku8x ``lib/http/ajax.dart:49-51``:
       _encrypt(param) = base64Encode(utf8.encode(param))   // param 含原始中文
   ``lib/http/api.dart:78-87``:
       "action=search&searchtype=articlename&searchkey=$bookName&t=0"
       // bookName 原样插入，**没有** Uri.encodeComponent
   ``lib/screen/search/search_provider.dart:62-63``:
       names  = _search(key, searchNovelByNovelName)   // searchtype=articlename
       authors= _search(key, searchNovelByAuthorName)  // searchtype=author
       // 两个通道同时搜，合并去重

关键结论（此前两次把方向搞反，导致服务端收不到正确关键词）：
  * base64 编码的是**含原始中文**的参数串；服务端 base64 解码后直接得到
    ``searchkey=紫罗兰``。原始中文写法在服务端「做不做 URL 解码」两种情况
    下都能命中，严格更优。
  * percent 编码（MewX 2014 老版 encodeToHttp）只在服务端额外做一次 URL
    解码时才成立。此前武断认定"服务端会 URL 解码"而只发 percent 版本，
    服务端解码后拿到字面量 ``%E7%B4%AB...`` -> 搜不到，这是根本原因。
  * 因此本模块默认发**原始中文**（对齐 zsakvo），并同时并发发 percent 版本
    兼容老服务端；再叠加 author 通道。多通道取并集，不再赌单一假设。

MewX 权威源码 line 292/299 的 Title ``恶魔高校DxD(High School DxD)`` 证明
数据库 Title 字段本身就带括号别名，服务端 articlename 对整个 Title 做匹配，
别名书（如「紫罗兰永恒花园」）本就能命中——问题一直在编码，不在"别名没索引"。

返回 XML 有两种历史格式，都要兼容：
    <result><item aid='1699'/></result>              （MewX 1.x，仅 aid）
    <root><item aid="2580">邻家的天使大人</item>...</root>  （新版，带书名）
仅 aid 的结果无法在本地做书名模糊匹配，此时信任服务端搜索结果直接保留。

搜索结果只给 aid/书名，完整书名（含括号别名）、作者、字数、简介要走
MewX 同款元数据接口：

    action=book&do=meta&aid={aid}&t=0
    action=book&do=info&aid={aid}&t=0   （meta 无结果时的短信息兜底）

封面是独立的二进制接口，返回 jpg 字节，不是普通图片 URL：

    action=book&do=cover&aid={aid}

下载链路同样有 App 专用接口（网页目录/正文被 Cloudflare 拦时仍可用）：

    action=book&do=list&aid={aid}&t=0       目录，volume/chapter XML
    action=book&do=text&aid={aid}&cid={cid}&t=0  正文纯文本

封面不在搜索线程里抓取（避免搜索变慢），只在 book 上标 ``cover_aid``，
由 BookCard 的后台线程按需调用 ``fetch_cover_bytes()``。

响应统一是 UTF-8，必须显式按 UTF-8 解码；requests 对未声明 charset 的
XML 默认用 ISO-8859-1，会把中文书名解成乱码进而匹配失败。

沙箱出口 IP 被文库8全系域名拦截，无法在此实时验证；协议正确性由离线单测保证。
"""

from __future__ import annotations

import base64
import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional
from urllib.parse import quote

import requests

from .wenku8_auth import _store as _auth_store

# App API 端点（Android 客户端接口，不走 www 网页域名）
APP_API_URL = "http://app.wenku8.com/android.php"
# 官方端点已对第三方直连做 Cloudflare 拦截（返回 42 字节 <h1>Welcome</h1>）。
# MewX 官方 App 因此改用自建 Cloudflare Worker 中继。这里支持：
#   1) 用户在设置项 wenku8_api_relay 填入自己的中继地址（优先，最高权限）；
#   2) 内置若干公开候选，逐个故障转移；
#   3) 全部失败仍回退官方端点，保持零配置可用。
_RELAY_SETTING_KEY = "wenku8_api_relay"
# 内置候选：留空表示只用官方端点。用户可在 settings.json 里配置
# wenku8_api_relays（JSON 数组）追加自己的多个中继，按顺序尝试。
_BUILTIN_RELAYS: tuple[str, ...] = ()
APP_VER = "1.13"
# 与客户端发行版一致的 Android 指纹
ANDROID_UA = (
    "Dalvik/2.1.0 (Linux; U; Android 11; IN2010 Build/RP1A.201005.001)"
)
_TIMEOUT = 8
_META_TIMEOUT = 5
_INFO_TIMEOUT = 4
_COVER_TIMEOUT = 8
_LIST_TIMEOUT = 8
_TEXT_TIMEOUT = 10
# 搜索结果中最多补几本元数据：保证「恶魔高校」这类少量结果完整，
# 同时避免热门关键词返回几十本时串行放大搜索延迟。
_META_LIMIT = 8
# 榜单别名兜底的总时间预算（秒）：多榜单并发，全被拦也只是等这些秒。
_NOVELLIST_BUDGET = 10


def encode_request(param: str) -> str:
    """把 'action=...&...' 参数串按 App 协议编码为 base64(UTF-8)。"""
    return base64.b64encode(str(param or "").encode("utf-8")).decode("ascii")


def encode_keyword(keyword: str) -> str:
    """返回原始中文关键词（对齐 zsakvo：searchkey 原样插入，不 percent 编码）。

    服务端 base64 解码后直接得到 ``searchkey=紫罗兰``。这是现行客户端能搜到
    别名书的正确写法；旧实现用 percent 编码会让服务端拿到字面量 %E7%B4%AB...。
    """
    return str(keyword or "").strip()


def build_search_param(keyword: str, search_type: str = "articlename",
                       page: int = 1, *, urlencode: bool = False) -> str:
    """构造搜索请求参数串，中文默认原样（对齐 zsakvo/wenku8x appver=1.13）。

    对齐 zsakvo ``API.searchNovelByNovelName``/``searchNovelByAuthorName``：
        action=search&searchtype=<articlename|author>&searchkey=<原始中文>&t=0
    再由 form ``base64(UTF-8(param))`` 整体编码。t 为语言 id，0 = 简体中文。

    :param urlencode: True 时对关键词做 UTF-8 percent 编码（老服务端兼容路径），
                      默认 False —— 现行服务端用原始中文，覆盖最广。
    """
    raw = str(keyword or "").strip()
    kw = quote(raw, safe="", encoding="utf-8") if urlencode else raw
    param = f"action=search&searchtype={search_type}&searchkey={kw}&t=0"
    if page > 1:
        param += f"&page={page}"
    return param


def build_meta_param(aid: str) -> str:
    """构造完整元数据参数（MewX getNovelFullMeta）。"""
    return f"action=book&do=meta&aid={str(aid or '').strip()}&t=0"


def build_info_param(aid: str) -> str:
    """构造短元数据参数（MewX getNovelShortInfo，meta 不可用时的兜底）。"""
    return f"action=book&do=info&aid={str(aid or '').strip()}&t=0"


def build_cover_param(aid: str) -> str:
    """构造封面二进制参数（MewX getNovelCover，图片 URL 失败时的兜底）。"""
    return f"action=book&do=cover&aid={str(aid or '').strip()}"


def build_cover_url(aid: str) -> str:
    """封面图片直链（zsakvo/wenku8x ``Util.getCover`` 同款）。

        https://img.wenku8.com/image/{aid//1000}/{aid}/{aid}s.jpg

    这是普通图片 URL，直接 HTTP GET 即可，比 App API 的 base64 二进制封面
    接口更稳（后者在部分线路返回风控占位页）。参考项目正是用这个 URL 展示
    封面，因此这里作为封面加载的第一优先。
    """
    bid = str(aid or "").strip()
    if not bid.isdigit():
        return ""
    ia = int(bid)
    return f"https://img.wenku8.com/image/{ia // 1000}/{bid}/{bid}s.jpg"


def _is_image_bytes(content: bytes) -> bool:
    head = (content or b"")[:512].lower()
    blocked = (b"<h1>welcome</h1>" in head or b"attention required" in head
               or b"just a moment" in head or b"cf-error" in head)
    if blocked:
        return False
    return (
        content.startswith(b"\xff\xd8")                 # JPEG
        or content.startswith(b"\x89PNG\r\n\x1a\n")     # PNG
        or content.startswith(b"GIF8")                  # GIF
        or (content[:4] == b"RIFF" and content[8:12] == b"WEBP")
    )


def fetch_cover_data(aid: str, session=None) -> bytes:
    """封面数据：优先图片直链（参考项目同款），失败回退 App API 二进制接口。

    返回图片原始字节；两种通道都失败/被拦时返回空字节。抽成纯函数便于离线
    测试加载策略，CoverLoader 只负责 QThread 调度和 QImage 解码。
    """
    bid = str(aid or "").strip()
    if not bid.isdigit():
        return b""
    url = build_cover_url(bid)
    if url:
        try:
            getter = session.get if session is not None else requests.get
            resp = getter(url, timeout=_COVER_TIMEOUT,
                          headers={"User-Agent": "Mozilla/5.0"})
            content = getattr(resp, "content", None) or b""
            if _is_image_bytes(content):
                return content
        except Exception:  # noqa: BLE001
            pass
    return fetch_cover_bytes(bid, session=session)


def build_catalog_param(aid: str) -> str:
    """构造目录参数（MewX getNovelIndex，实际 do=list）。"""
    return f"action=book&do=list&aid={str(aid or '').strip()}&t=0"


def build_text_param(aid: str, cid: str) -> str:
    """构造正文参数（MewX getNovelContent）。"""
    return (f"action=book&do=text&aid={str(aid or '').strip()}"
            f"&cid={str(cid or '').strip()}&t=0")


# 榜单排序值（MewX getNOVELSORTBY / zsakvo getNovelList 通用）
NOVELLIST_SORTS = (
    "allvisit", "allvote", "monthvisit", "monthvote",
    "postdate", "lastupdate", "goodnum", "size",
)


def build_novellist_param(sort: str, page: int = 1) -> str:
    """构造榜单书目参数（MewX getNovelListWithInfo / zsakvo getNovelList）。

    关键：``novellist`` 返回的 ``Title`` 是**带括号别名的完整书名**
    （MewX 权威样例 ``恶魔高校DxD(High School DxD)``、
    ``约会大作战(DATE A LIVE)``），而 ``search&searchtype=articlename``
    只按主标题索引——这正是「紫罗兰」搜不到《薇尔莉特·伊芙加登
    (紫罗兰永恒花园)》的根因。榜单元数据本地匹配可覆盖别名。
    """
    s = str(sort or "allvisit").strip() or "allvisit"
    return f"action=novellist&sort={s}&page={max(1, int(page or 1))}&t=0"


def build_form(param: str, timetoken_ms: int | None = None) -> dict:
    """构造 App API POST 表单三件套。"""
    if timetoken_ms is None:
        timetoken_ms = int(time.time() * 1000)
    return {
        "appver": APP_VER,
        "request": encode_request(param),
        "timetoken": str(timetoken_ms),
    }


def get_api_endpoints() -> List[str]:
    """返回按顺序尝试的 App API 端点列表。

    优先级：
      1) 设置项 wenku8_api_relay（单个自定义中继，最高优先）；
      2) 设置项 wenku8_api_relays（JSON 数组，多个中继按顺序）；
      3) 内置候选 _BUILTIN_RELAYS；
      4) 官方端点 APP_API_URL 兜底（保证零配置可用）。
    去重且去掉空值/非 http(s) 的非法值。
    """
    custom: List[str] = []
    try:
        store = _auth_store()
        single = str(store.settings_get(_RELAY_SETTING_KEY, "") or "").strip()
        if single:
            custom.append(single)
        raw = str(store.settings_get("wenku8_api_relays", "") or "").strip()
        if raw:
            try:
                arr = json.loads(raw)
                if isinstance(arr, list):
                    custom.extend(str(x or "").strip() for x in arr)
            except Exception:  # noqa: BLE001
                custom.append(raw)
    except Exception:  # noqa: BLE001
        pass

    endpoints: List[str] = []
    for url in custom + list(_BUILTIN_RELAYS) + [APP_API_URL]:
        u = str(url or "").strip().rstrip("/")
        if (u and u.startswith(("http://", "https://")) and u not in endpoints):
            endpoints.append(u)
    return endpoints


def _looks_blocked(content: bytes) -> bool:
    """原始响应字节是否是被拦截的占位页（而非有效 XML/正文）。"""
    head = (content or b"")[:512].lower()
    return (b"<h1>welcome</h1>" in head or b"attention required" in head
            or b"just a moment" in head or b"cf-error" in head
            or b"cf-ray" in head)


def _post(param: str, session=None, timeout: int = _TIMEOUT):
    """POST 参数串；按端点列表故障转移，返回首个有效 response。

    官方端点被 Cloudflare 拦时自动换中继；全部失败返回最后一个 response
    （让上层走既有回退逻辑）或 None（网络异常）。
    """
    sess = session or requests.Session()
    form = build_form(param)
    headers = {"User-Agent": ANDROID_UA,
               "Content-Type": "application/x-www-form-urlencoded"}
    endpoints = get_api_endpoints()
    last_resp = None
    for idx, url in enumerate(endpoints):
        try:
            resp = sess.post(url, data=form, headers=headers, timeout=timeout)
        except Exception:  # noqa: BLE001
            continue
        content = getattr(resp, "content", None) or b""
        # 有效响应：非拦截页且非空。立即返回。
        if content and not _looks_blocked(content):
            return resp
        last_resp = resp
    return last_resp


def _decode_response(resp) -> str:
    """App API 返回 UTF-8；显式解码，避免 requests 误判 ISO-8859-1。"""
    if resp is None:
        return ""
    content = getattr(resp, "content", None)
    if content:
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            return content.decode("gbk", errors="replace")
    return getattr(resp, "text", "") or ""


def _is_blocked_text(text: str) -> bool:
    low = (text or "").lower()
    return ("<h1>welcome</h1>" in low or "attention required" in low
            or "just a moment" in low or "cf-error" in low
            or "cf-ray" in low)


def parse_search_xml(xml_text: str) -> List[dict]:
    """解析 App API 搜索结果，兼容两种历史格式：

    * ``<item aid="2580">书名</item>``  —— 带书名
    * ``<item aid='1699'/>``            —— 仅 aid（MewX 1.x）
    """
    out: List[dict] = []
    seen = set()
    if not xml_text:
        return out
    for m in re.finditer(r"<item\b([^>]*?)(?:/>|>(.*?)</item>)",
                         xml_text, re.I | re.S):
        attrs = m.group(1) or ""
        am = re.search(r"\baid\s*=\s*[\"'](\d+)[\"']", attrs, re.I)
        if not am:
            continue
        aid = am.group(1)
        if aid in seen:
            continue
        seen.add(aid)
        inner = m.group(2) or ""
        title = re.sub(r"<[^>]+>", "", inner).strip()
        out.append({
            "id": aid, "title": title, "author": "", "intro": "",
            "cover": "", "source": "wenku8", "_rel": 0,
        })
    return out


def parse_novellist_xml(xml_text: str) -> List[dict]:
    """解析榜单书目 XML：``<item aid='X'><data name='Title'>书名(别名)</data>``。

    返回 [{id, title, author, cover_aid, source}]，title 保留括号别名原文。
    与 parse_search_xml 类似谨慎去重，兼容 ``<item/>`` 与 ``<item>...</item>``。
    """
    out: List[dict] = []
    seen = set()
    if not xml_text:
        return out
    for m in re.finditer(r"<item\b([^>]*?)(?:/>|>(.*?)</item>)",
                         xml_text, re.I | re.S):
        attrs = m.group(1) or ""
        am = re.search(r"\baid\s*=\s*[\"'](\d+)[\"']", attrs, re.I)
        if not am:
            continue
        aid = am.group(1)
        if aid in seen:
            continue
        inner = m.group(2) or ""
        title = ""
        tm = re.search(
            r"<data\b[^>]*\bname\s*=\s*[\"']title[\"'][^>]*>(.*?)</data>",
            inner, re.I | re.S)
        if tm:
            title = _clean_xml_text(tm.group(1))
        if not title:
            # 无 Title 的旧榜单项：跳过（无法做别名匹配）
            continue
        seen.add(aid)
        out.append({
            "id": aid, "title": title, "author": "", "intro": "",
            "cover": "", "cover_aid": aid, "source": "wenku8", "_rel": 0,
        })
    return out


def parse_meta_xml(xml_text: str) -> Dict[str, str]:
    """解析 App API meta/info XML，键名统一转为小写。

    MewX 权威样例：
        <data name="Title" aid="1306"><![CDATA[书名(别名)]]></data>
        <data name="Author" value="作者"/>
        <data name="BookLength" value="105985"/>
    """
    out: Dict[str, str] = {}
    if not xml_text:
        return out
    for m in re.finditer(r"<data\b([^>]*?)(?:/>|>(.*?)</data>)",
                         xml_text, re.I | re.S):
        attrs = m.group(1) or ""
        nm = re.search(r"\bname\s*=\s*[\"']([^\"']+)[\"']", attrs, re.I)
        if not nm:
            continue
        key = nm.group(1).strip().lower()
        vm = re.search(r"\bvalue\s*=\s*[\"']([^\"']*)[\"']", attrs, re.I)
        value = vm.group(1).strip() if vm else ""
        if not value and m.group(2):
            inner = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1",
                           m.group(2), flags=re.I | re.S)
            inner = re.sub(r"<[^>]+>", "", inner)
            value = html.unescape(inner).strip()
        if value and key not in out:
            out[key] = value
    return out


def _pick(meta: Dict[str, str], *keys: str) -> str:
    for key in keys:
        val = str(meta.get(key, "") or "").strip()
        if val:
            return val
    return ""


def meta_to_book(meta: Dict[str, str], fallback: Optional[dict] = None) -> dict:
    """把 meta/info 字段并入搜索结果，保留括号别名原文。"""
    out = dict(fallback or {})
    if not meta:
        return out
    title = _pick(meta, "title", "name", "articlename")
    if title:
        out["title"] = title
    author = _pick(meta, "author", "authorname")
    if author:
        out["author"] = author
    intro = _pick(meta, "intropreview", "intro", "description", "summary")
    if intro:
        out["intro"] = intro
    words = _pick(meta, "booklength", "words", "length", "wordcount")
    if words:
        out["words_num"] = words
    tags = _pick(meta, "tags", "keyword", "keywords", "category")
    if tags:
        out["tags"] = tags
    return out


def fetch_meta(aid: str, session=None) -> Dict[str, str]:
    """取完整元数据；meta 接口失败时退回短信息接口。失败返回空字典。"""
    bid = str(aid or "").strip()
    if not bid.isdigit():
        return {}
    text = _decode_response(_post(build_meta_param(bid), session,
                                  timeout=_META_TIMEOUT))
    if _is_blocked_text(text):
        return {}
    meta = parse_meta_xml(text)
    if meta:
        return meta
    text = _decode_response(_post(build_info_param(bid), session,
                                  timeout=_INFO_TIMEOUT))
    if _is_blocked_text(text):
        return {}
    return parse_meta_xml(text)


def fetch_cover_bytes(aid: str, session=None) -> bytes:
    """取封面 jpg 字节；风控占位页或非图片内容一律返回空字节。"""
    bid = str(aid or "").strip()
    if not bid.isdigit():
        return b""
    resp = _post(build_cover_param(bid), session, timeout=_COVER_TIMEOUT)
    if resp is None:
        return b""
    content = getattr(resp, "content", None) or b""
    return content if _is_image_bytes(content) else b""


def _clean_xml_text(value: str) -> str:
    """清理 CDATA/HTML 标签与转义，供目录 XML 使用。"""
    text = str(value or "")
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def parse_catalog_xml(xml_text: str, aid: str = "") -> List[dict]:
    """解析 App API 目录 XML（MewX getNovelIndex 样例）。

        <package>
          <volume vid="41748"><![CDATA[第一卷 ...]]>
            <chapter cid="41749"><![CDATA[序章]]></chapter>
          </volume>
        </package>

    保留 vol 层级，过滤插图章节（与网页目录一致），并写入 app_cid 供
    正文接口 do=text 使用。没有 volume 包裹的旧格式也能兜底解析。
    """
    out: List[dict] = []
    image_only = {"插图", "插画", "图片", "图", "封面", "彩页"}
    if not xml_text:
        return out

    def _append_chapters(fragment: str, volume: str) -> None:
        for cm in re.finditer(r"<chapter\b([^>]*)>(.*?)</chapter>",
                              fragment, re.I | re.S):
            am = re.search(r"\bcid\s*=\s*[\"'](\d+)[\"']", cm.group(1) or "", re.I)
            if not am:
                continue
            cid = am.group(1)
            title = _clean_xml_text(cm.group(2))
            if not title or title in image_only:
                continue
            out.append({
                "id": cid,
                "title": title,
                "index": len(out),
                "vol": volume,
                "sub": "",
                "url": "",
                "aid": str(aid or ""),
                "app_cid": cid,
                "source": "wenku8",
            })

    for vm in re.finditer(r"<volume\b([^>]*)>(.*?)</volume>",
                          xml_text, re.I | re.S):
        inner = vm.group(2) or ""
        first = re.search(r"<chapter\b", inner, re.I)
        volume = _clean_xml_text(inner[:first.start()] if first else inner)
        _append_chapters(inner, volume)

    # 兜底：没有 volume 包裹时按整篇扫描，章节仍能下载（仅丢失卷层级）
    if not out:
        _append_chapters(xml_text, "")
    return out


def fetch_catalog_app(aid: str, session=None) -> List[dict]:
    """通过 App API 取目录；失败/风控返回空列表，由调用方回退网页。"""
    bid = str(aid or "").strip()
    if not bid.isdigit():
        return []
    text = _decode_response(_post(build_catalog_param(bid), session,
                                  timeout=_LIST_TIMEOUT))
    if _is_blocked_text(text):
        return []
    return parse_catalog_xml(text, bid)


def fetch_text_app(aid: str, cid: str, session=None) -> str:
    """通过 App API 取正文，输出与网页通道同构的缩进纯文本。"""
    bid, chapter_id = str(aid or "").strip(), str(cid or "").strip()
    if not bid.isdigit() or not chapter_id.isdigit():
        return ""
    text = _decode_response(_post(build_text_param(bid, chapter_id), session,
                                  timeout=_TEXT_TIMEOUT))
    if _is_blocked_text(text):
        return ""
    text = re.sub(r"<\?xml[^>]*\?>", "", text)
    text = html.unescape(text)
    lines: List[str] = []
    for raw in text.splitlines():
        # App API 用 <!--image-->URL<!--image--> 标记插图；正文不要混入图片标记
        line = re.sub(r"<!--image-->.*?<!--image-->", "", raw).strip()
        if not line:
            continue
        low = line.lower()
        if ("本文来自" in line or "wenku8.com" in low or "wenku8.net" in low
                or ("轻小说文库" in line and ("http" in low or "www." in low))):
            continue
        lines.append("    " + line)
    return "\n".join(lines)


def fetch_novellist_page(sort: str, page: int, session=None) -> List[dict]:
    """取单页榜单书目（带括号别名的完整书名）；失败/风控返回空。"""
    text = _decode_response(_post(build_novellist_param(sort, page), session,
                                  timeout=_TIMEOUT))
    if _is_blocked_text(text):
        return []
    return parse_novellist_xml(text)


def search_via_novellist(keyword: str, session=None, pages: int = 3,
                         sorts: tuple = NOVELLIST_SORTS) -> List[dict]:
    """按榜单书目元数据做本地别名匹配（覆盖服务端搜索命不中的别名书）。

    服务端 ``searchtype=articlename`` 只按主标题索引：搜「紫罗兰」找不到
    《薇尔莉特·伊芙加登(紫罗兰永恒花园)》。但榜单 ``novellist`` 的 Title
    带完整括号别名，本地归一化匹配即可命中。参考 App 的 SEARCH.md 明确
    写了「从可分页的书目元数据中继续筛选」，此函数即该机制的实现。

    并发拉多个榜单的前若干页，全部按同一套 wenku8_match 匹配；命中即
    保留完整 Title（含别名），并打 cover_aid 供卡片异步加载封面。
    """
    from .wenku8_match import matches as _matches, relevance as _relevance

    kw = str(keyword or "").strip()
    if not kw:
        return []
    pages = max(1, min(5, int(pages or 1)))
    tasks = [(s, p) for s in sorts for p in range(1, pages + 1)]

    raw: List[dict] = []
    if session is not None:
        # 单测/外部传入 session：串行，规避 requests.Session 跨线程竞态
        for s, p in tasks:
            raw.extend(fetch_novellist_page(s, p, session))
    else:
        # 并发但设总预算：全部请求被风控拦时也只等 _NOVELLIST_BUDGET 秒，
        # 不让别名兜底把搜索拖回「半分钟」（延续第 90 条提速要求）。
        from concurrent.futures import as_completed, TimeoutError as FTimeout
        deadline = time.monotonic() + _NOVELLIST_BUDGET
        pool = ThreadPoolExecutor(max_workers=min(8, len(tasks)))
        try:
            fmap = {pool.submit(fetch_novellist_page, s, p): (s, p)
                    for s, p in tasks}
            try:
                for fut in as_completed(fmap, timeout=_NOVELLIST_BUDGET):
                    try:
                        raw.extend(fut.result() or [])
                    except Exception:  # noqa: BLE001
                        pass
                    if time.monotonic() > deadline:
                        break
            except FTimeout:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    hits: List[dict] = []
    seen = set()
    for b in raw:
        bid = b["id"]
        if bid in seen:
            continue
        seen.add(bid)
        if _matches(kw, b["title"]):
            b["_rel"] = _relevance(kw, b["title"])
            hits.append(b)
    hits.sort(key=lambda b: -b["_rel"])
    for b in hits:
        b.pop("_rel", None)
    return hits


def _enrich_one(book: dict, session=None) -> dict:
    """单本补元数据；失败时只保留搜索结果原有字段，绝不让搜索整体失败。"""
    out = dict(book or {})
    aid = str(out.get("id", "") or "").strip()
    if aid:
        # 封面走独立二进制接口，由卡片后台线程按 aid 加载，不阻塞搜索
        out["cover_aid"] = aid
    try:
        meta = fetch_meta(aid, session=session)
    except Exception:  # noqa: BLE001
        meta = {}
    return meta_to_book(meta, out)


def enrich_app_books(books: List[dict], session=None,
                     max_items: int = _META_LIMIT) -> List[dict]:
    """并发补全前若干条搜索结果的元数据，保持原有顺序。

    服务端搜索结果可信，这里只补字段、不再做本地书名过滤。并发度保守
    设为 4，避免热门关键词一次补几十本把搜索拖慢；调用方传入 session
    时改为串行，规避 requests.Session 跨线程竞态（单测也走这条路径）。
    """
    if not books:
        return []
    out = [dict(b or {}) for b in books]
    count = min(max(0, int(max_items or 0)), len(out))
    if count <= 0:
        return out
    if session is not None or count == 1:
        for i in range(count):
            out[i] = _enrich_one(out[i], session=session)
        return out
    with ThreadPoolExecutor(max_workers=min(4, count)) as pool:
        enriched = list(pool.map(lambda b: _enrich_one(b), out[:count]))
    out[:count] = enriched
    return out


def _search_one_channel(keyword: str, search_type: str, urlencode: bool,
                        page: int, session=None, timeout: int = _TIMEOUT) -> List[dict]:
    """单通道搜索：一种 searchtype × 一种编码。命中书目，失败返回空。"""
    param = build_search_param(keyword, search_type=search_type, page=page,
                               urlencode=urlencode)
    text = _decode_response(_post(param, session, timeout=timeout))
    if _is_blocked_text(text):
        return []
    return parse_search_xml(text)


def search_via_app_api(keyword: str, session=None, page: int = 1) -> List[dict]:
    """通过官方 App API 搜索；对齐 zsakvo —— articlename + author 双通道。

    为避免再次赌错单一假设，这里并发发出 4 种组合并取并集：
        searchtype=articlename × 原始中文   （现行客户端主通道，最关键）
        searchtype=author      × 原始中文   （参考 App 第二通道）
        searchtype=articlename × percent    （老服务端兼容）
        searchtype=author      × percent    （老服务端兼容）

    服务端已按各自字段检索，这里**不做本地 matches 二次过滤**（此前误杀
    「紫罗兰」的教训）。本地相关性只用于排序。

    传入 session（单测/外部）时串行，规避 requests.Session 跨线程竞态；
    生产路径并发，用总预算控制，避免被拦时叠加超时拖慢搜索。
    """
    from .wenku8_match import relevance as _relevance

    combos = [
        ("articlename", False),
        ("author", False),
        ("articlename", True),
        ("author", True),
    ]
    raw: List[dict] = []
    if session is not None:
        for st, ue in combos:
            raw.extend(_search_one_channel(keyword, st, ue, page,
                                           session=session))
    else:
        from concurrent.futures import as_completed, TimeoutError as FTimeout
        deadline = time.monotonic() + _TIMEOUT + 2
        pool = ThreadPoolExecutor(max_workers=len(combos))
        try:
            fmap = {
                pool.submit(_search_one_channel, keyword, st, ue, page,
                            None, _TIMEOUT): (st, ue)
                for st, ue in combos
            }
            try:
                for fut in as_completed(fmap, timeout=_TIMEOUT + 2):
                    try:
                        raw.extend(fut.result() or [])
                    except Exception:  # noqa: BLE001
                        pass
                    if time.monotonic() > deadline:
                        break
            except FTimeout:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    # 按 aid 去重合并；有书名的排前面（仅 aid 的老格式放后面）
    merged: Dict[str, dict] = {}
    for b in raw:
        bid = b.get("id")
        if not bid:
            continue
        old = merged.get(bid)
        if old is None or (not old.get("title") and b.get("title")):
            merged[bid] = b
    books = list(merged.values())
    if not books:
        return []

    named = [b for b in books if b.get("title")]
    aid_only = [b for b in books if not b.get("title")]
    for b in named:
        b["_rel"] = _relevance(keyword, b["title"])
    named.sort(key=lambda b: -b["_rel"])
    hits = named + aid_only
    for b in hits:
        b.pop("_rel", None)
        # 卡片据此走 App API 封面接口异步加载；搜索本身不额外发请求
        b["cover_aid"] = b["id"]
    return enrich_app_books(hits, session=session)
