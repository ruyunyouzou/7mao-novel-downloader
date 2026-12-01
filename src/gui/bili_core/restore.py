# -*- coding: utf-8 -*-
"""正文段落顺序还原（移植自 bili_novel_packer 的 BiliNovelRestore）。

哔哩轻小说用 chapterlog.js 把有效正文段落打乱，插入诱饵段落；原脚本只移动
有效且非空的直接 <p> 节点，其它子节点保持原位。还原算法：

1. 收集 #acontent 下所有「有效正文段落」（非空直接 <p>）及其槽位；
2. 前 fixedLength 个段落固定不动，后面的用 LCG 驱动的 Fisher-Yates 洗牌还原；
3. 把还原后的段落放回原槽位，其它节点（图片、空行、诱饵标记）不动。

这样既还原正文顺序，又保留插图与段落间的结构。
"""

from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

from bs4 import BeautifulSoup, NavigableString, Tag

from .chapterlog import ShuffleParams

_CONTENT_SELECTORS = ("#acontent", ".bcontent")
_WS_RE = re.compile(r"\s+")

# 诱饵/隐藏元素选择器（来自 bestnite 的 cleanChapterContent + Playwright 隐藏检测）
_AD_SELECTORS = (
    ".cgo", ".csgo", ".co", ".google-auto-placed", "ins.adsbygoogle", "center",
)


def is_shuffle_paragraph(node) -> bool:
    """对应 Dart _isShuffleParagraph：非空直接 <p> 元素。"""
    return (
        isinstance(node, Tag)
        and node.name == "p"
        and bool(_WS_RE.sub("", node.get_text()).strip())
    )


def build_restore_indices(paragraph_count: int, params: ShuffleParams) -> List[int]:
    """生成每个当前段落应放回的目标槽位索引。

    indices[i] 表示“当前第 i 个段落”应放到还原后的第 indices[i] 个位置。
    前 fixedLength 固定，之后用 LCG + Fisher-Yates 打乱。
    """
    if paragraph_count <= 0:
        return []
    fixed = list(range(min(params.fixedLength, paragraph_count)))
    shuffled = list(range(len(fixed), paragraph_count))
    if len(shuffled) > 1 and params.mod:
        seed = params.seed
        for i in range(len(shuffled) - 1, 0, -1):
            seed = (seed * params.a + params.c) % params.mod
            # 与 Dart 的 (seed / mod * (i+1)).floor() 等价；用整数乘法避免浮点误差
            j = (seed * (i + 1)) // params.mod
            shuffled[i], shuffled[j] = shuffled[j], shuffled[i]
    return fixed + shuffled


def restore_content(content: Tag, params: ShuffleParams) -> None:
    """原地还原一个 #acontent 容器内的段落顺序。"""
    children = list(content.children)
    slots: List[int] = []
    paragraphs: List[Tag] = []
    for idx, node in enumerate(children):
        if is_shuffle_paragraph(node):
            slots.append(idx)
            paragraphs.append(node)
    if not paragraphs:
        return

    indices = build_restore_indices(len(paragraphs), params)
    restored: List[Optional[Tag]] = [None] * len(paragraphs)
    for i, para in enumerate(paragraphs):
        target = indices[i]
        if 0 <= target < len(restored):
            restored[target] = para
    # 空槽兜底：理论上不会发生，防御性处理
    restored = [p if p is not None else paragraphs[i] for i, p in enumerate(restored)]

    for slot, para in zip(slots, restored):
        children[slot] = para
    # 重建子节点列表
    for child in list(content.children):
        child.extract()
    for child in children:
        content.append(child)


def restore_html(html: str, params: ShuffleParams,
                 clean_ads: bool = True) -> str:
    """还原一段章节 HTML 的段落顺序，返回 HTML 字符串。"""
    soup = BeautifulSoup(html, "html.parser")
    content = next((soup.select_one(sel) for sel in _CONTENT_SELECTORS
                    if soup.select_one(sel)), None)
    if content is None:
        return html
    if clean_ads:
        for sel in _AD_SELECTORS:
            for node in content.select(sel):
                node.decompose()
    restore_content(content, params)
    return str(content)


def clean_ad_nodes(content: Tag) -> None:
    """仅做广告/隐藏诱饵清理，不改变段落顺序。"""
    for sel in _AD_SELECTORS:
        for node in content.select(sel):
            node.decompose()
    # 处理内联 display:none / transform:matrix(0,0,0,0,0,0) 的诱饵段落
    for node in list(content.find_all(True)):
        # 前一个节点 decompose() 后，其后代的 attrs 可能被置为 None，
        # 此时 node.get() 会抛 AttributeError；跳过这些已失效节点。
        if node is None or getattr(node, "attrs", None) is None:
            continue
        style = node.get("style", "") or ""
        if re.search(r"display\s*:\s*none", style, re.I):
            node.decompose()
            continue
        if re.search(r"transform\s*:\s*matrix\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)", style, re.I):
            node.decompose()


def extract_text(html: str, clean_ads: bool = True) -> str:
    """从章节 HTML 提取纯文本正文（换行分段），供 TXT/EPUB 渲染。"""
    soup = BeautifulSoup(html, "html.parser")
    content = next((soup.select_one(sel) for sel in _CONTENT_SELECTORS
                    if soup.select_one(sel)), None)
    if content is None:
        return ""
    if clean_ads:
        clean_ad_nodes(content)
    lines: List[str] = []
    for child in content.children:
        if isinstance(child, Tag) and child.name in ("p", "div", "br"):
            text = _WS_RE.sub(" ", child.get_text(" ", strip=True)).strip()
            if text:
                lines.append(text)
        elif isinstance(child, NavigableString):
            text = str(child).strip()
            if text:
                lines.append(text)
    if not lines:
        # 兜底：直接取整块文本
        return _WS_RE.sub(" ", content.get_text(" ", strip=True)).strip()
    return "\n\n".join(lines)
