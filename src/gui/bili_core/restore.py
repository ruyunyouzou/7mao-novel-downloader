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

# ---- 转载/录入声明清洗（复用文库8全书通用规则，仅作用于哔哩内核） ----
# 哔哩轻小说正文同样来自轻之国度/天使动漫等录入组，每卷首章附带录入组声明：
# 分隔线 + 作者/插画/译者/扫图/录入/校对 + 免责声明。它不是正文，须删除。
# 规则不绑定任何书名/人名，按字段标签 + 录入组标记识别，全书通用。
_CREDIT_LABEL_RE = re.compile(
    r"^\s*(作者|插图|插画|译者|翻译|图源|扫图|扫瞄|录入|修图|校对|台版|原作|责编|首发|"
    r"二校|三校|初校|复校|排版|整理|制作|监制|统筹|校对|美编|封面|图源|提供)"
    r"\s*[：:／/]")
_CREDIT_MARK_RE = re.compile(
    r"轻之国度|天使动漫|录入组|汉化组|翻译组|字幕组|仅供个人学习|禁作商业用途|"
    r"24\s*小时内删除|请(尊重|体谅|理解).{0,24}(扫图|录入|校对|翻译|图源)|"
    r"转载请.{0,4}保留信息|严禁转载|转载信息|卷首信息|"
    r"所录入的每一本书里|扫图者有很大一部分功劳|转自|"
    r"SOSG论坛|轻之国度|light[- ]?novel\.us|www\.sosg\.net")
_CREDIT_RULE_RE = re.compile(r"^\s*[─—－\-_＝=]{6,}\s*$")

# 站点偶发把这段提示拼在正文段落末尾（不是正文内容），会连带插图一起缺失。
# 括号包裹 + 「加載失敗/加载失败」即可识别，不影响任何正常小说正文。
_SITE_ERROR_RE = re.compile(
    r"[（(][^）)]{0,6}(?:加載失敗|加载失败|加載失败|加载失敗)[^）)]{0,30}[）)]"
)


def strip_site_error(text: str) -> str:
    """删除站点「內容加載失敗！請刷新或更換瀏覽器」错误提示。"""
    return _SITE_ERROR_RE.sub("", text or "")


def _text_with_breaks(node: Tag) -> str:
    """提取节点文本，把 <br> 转成换行（保留段落内声明的逐行结构）。"""
    parts: List[str] = []
    for child in node.children:
        if isinstance(child, Tag) and child.name == "br":
            parts.append("\n")
        elif isinstance(child, NavigableString):
            parts.append(str(child))
        elif isinstance(child, Tag):
            parts.append(child.get_text())
    text = "".join(parts)
    # 每行单独压缩空白，保留换行
    return "\n".join(_WS_RE.sub(" ", line).strip() for line in text.split("\n")).strip("\n")


def _is_credit_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    return bool(_CREDIT_LABEL_RE.match(s) or _CREDIT_MARK_RE.search(s)
                or _CREDIT_RULE_RE.match(s))


def strip_credit_block(lines: List[str]) -> List[str]:
    """删除录入组「转载信息」块，保留其余正文（全书通用）。

    扫描所有行：找到连续声明行构成的块，当块内同时含「录入组标记」和
    「字段标签」（或 ≥3 个字段），才判定为声明块整体删除。单行
    「作者：xxx」或零散标注不会被误删——宁可漏删也不误删正文。

    哔哩的声明常与「插图」标题同段、从第二行才开始，故不能只查章首首行。
    """
    n = len(lines)
    out: List[str] = []
    i = 0
    while i < n:
        if not _is_credit_line(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        # 收集连续声明行块（允许块内空行）
        j = i
        labels: set = set()
        marks = 0
        block_start = i
        while j < n and (j - block_start) < 30:
            s = lines[j].strip()
            if not s:
                k = j + 1
                while k < n and not lines[k].strip():
                    k += 1
                if k < n and _is_credit_line(lines[k]):
                    j = k
                    continue
                break
            if not _is_credit_line(s):
                break
            m = _CREDIT_LABEL_RE.match(s)
            if m:
                labels.add(m.group(1))
            if _CREDIT_MARK_RE.search(s):
                marks += 1
            j += 1
        # 判定块是否真为声明：标记 + 字段，或 3 个以上字段
        is_credit = (marks >= 1 and len(labels) >= 1) or len(labels) >= 3
        if is_credit:
            i = j  # 整块丢弃
        else:
            out.append(lines[i])  # 单条零散行保留，不误删正文
            i += 1
    return out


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


def extract_text(html: str, clean_ads: bool = True,
                 strip_credit: bool = True) -> str:
    """从章节 HTML 提取纯文本正文（换行分段），供 TXT/EPUB 渲染。

    :param strip_credit: 是否删除章首录入组「转载信息」块（默认删除）
    """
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
            # 把段落内的 <br> 转成换行，便于逐行识别夹在中间的录入组声明；
            # 之后再按单行压缩空白，正文段落的展示效果与原来一致。
            text = _text_with_breaks(child)
            if text:
                lines.append(text)
        elif isinstance(child, NavigableString):
            text = str(child).strip()
            if text:
                lines.append(text)
    if not lines:
        # 兜底：直接取整块文本
        text = _WS_RE.sub(" ", content.get_text(" ", strip=True)).strip()
        text = strip_site_error(text)
        if strip_credit:
            text = "\n".join(strip_credit_block(text.split("\n")))
        return text

    # 把所有段落打平成单行，做全局连续声明块检测后删除，再按段落合并。
    # 站点的录入组声明既可能是独立 <p>（段落），也可能用 <br> 同段分隔，
    # 打平后统一识别；每个原始段落最终仍以一个「空行分隔的块」呈现。
    # 站点错误提示先清洗，再进行录入组声明块识别，避免干扰检测
    lines = [strip_site_error(line).strip() for line in lines]
    lines = [line for line in lines if line]
    if strip_credit:
        flat: List[str] = []
        for block in lines:
            for s in block.split("\n"):
                s = _WS_RE.sub(" ", s).strip()
                if s:
                    flat.append(s)
        lines = strip_credit_block(flat)
    # 段落之间用单换行：与其他三源正文结构一致。EPUB 渲染时 \n→<br/>，
    # 双换行会多出一个空行、让段间距翻倍（用户反馈每本书都偏大）。
    # strip_credit 已把每个段落块打平成单行，单行 join 不会丢失任何正文。
    return "\n".join(lines)
