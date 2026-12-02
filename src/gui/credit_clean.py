# -*- coding: utf-8 -*-
"""轻小说「卷首信息 / 转载信息 / 录入组声明」通用清洗规则。

文库8 与哔哩轻小说的卷首声明来源高度重叠（轻之国度 / 天使动漫 / SOSG /
轻书架等录入组），但模板千差万别：

- 简体 / 繁体混用：``录入``/``錄入``、``插画``/``插畫``、``译者``/``譯者``；
- 措辞差异：``转载请保留信息``/``轉載請保留完整的資訊``；
- 域名差异：``lightnovel.cn``、``light-novel.us``、``sosg.net``、``acgdmzy.com``；
- 字段顺序、是否带分隔线、是否夹带免责声明都不固定。

本模块不绑定书名、人名、具体录入组 URL 或固定句子，而是用
**字段标签 + 语义标记 + 结构位置** 三重特征识别：

1. 字段标签：``作者/插画/译者/图源/扫图/录入/校对/修图`` 及其繁体写法；
2. 语义标记：录入组名、免责声明、``转自``、``转载请保留…``、站点域名；
3. 结构约束：必须是连续声明块，且同时具备标记与足够多的字段标签。

"宁可漏删一条信息，也不误删正文" 是硬底线：单行 ``作者：xxx``、正文里的
URL、语气破折号、普通章节标题都不能被误伤。
"""

from __future__ import annotations

import re
from typing import List, Sequence

# 字段标签：简繁通吃，兼容全角斜杠（贴吧系常用「／」）。
# 捕获组用于统计块内「不同字段」数量，避免靠行数误判。
_LABEL_RE = re.compile(
    r"^\s*(书名|書名|作者|原作|原著|插图|插画|插圖|插畫|译者|譯者|翻译|翻譯|"
    r"图源|圖源|扫图|掃圖|扫瞄|掃瞄|录入|錄入|修图|修圖|校对|校對|台版|"
    r"责编|責編|首发|首發|二校|三校|初校|复校|復校|第一校对|第一校對|"
    r"第二校对|第二校對|排版|整理|制作|製作|监制|監制|監製|统筹|統籌|"
    r"项目统筹|項目統籌|美编|美編|美工|文本检查|文本檢查|机械设计|機械設計|"
    r"封面|提供|简介|簡介)\s*[：:／/]"
)

# 录入组标记 / 免责声明 / 站点域名。
# 刻意用语义片段而非整句匹配，才能覆盖各站翻译腔与简繁差异。
_MARK_RE = re.compile(
    r"轻之国度|輕之國度|天使动漫|天使動漫|录入组|錄入組|自录组|自錄組|"
    r"录组|錄組|汉化组|漢化組|翻译组|翻譯組|字幕组|字幕組|轻书架|輕書架|"
    r"录入信息|錄入資訊|录入/翻译信息|錄入/翻譯資訊|翻译信息|翻譯資訊|"
    r"制作信息|製作資訊|"
    r"(?:www\.)?(?:light[-\s]?novel\.(?:cn|com|net|org|us)|"
    r"sosg\.(?:net|org)|acgdmzy\.com|tsdm\.net\.cn)|"
    r"acgdmzy|sosg|tsdm|LK与TSDM|LK與TSDM|"
    r"仅供个人学习|僅供個人學習|禁作商业用途|禁作商業用途|"
    r"不可修改文本档|不可修改文本檔|"
    r"(?:24|[0-9]{1,3})\s*(?:小时|小時|時)?\s*(?:内|內)?\s*(?:删除|刪除)|"
    r"不负担任何责任|不負擔任何責任|"
    r"(?:请|請)(?:尊重|体谅|體諒|理解).{0,32}"
    r"(?:翻译|翻譯|扫图|掃圖|录入|錄入|校对|校對|图源|圖源|修图|修圖)|"
    r"(?:转载|轉載)\s*(?:请|請)?\s*.{0,10}保留(?:完整)?的?"
    r"(?:资讯|資訊|信息)|"
    r"严禁转载|嚴禁轉載|禁止转载|禁止轉載|"
    r"转载信息|轉載資訊|转载资讯|卷首信息|卷首資訊|"
    r"所录入的每一本书里|所錄入的每一本書裡|"
    r"扫图者有很大一部分功劳|掃圖者有很大的一部分功勞|"
    r"转自|轉自",
    re.IGNORECASE,
)

# 纯分隔线：常见录入组模板用它把声明与正文隔开。
_RULE_RE = re.compile(r"^\s*[─—－_＝=━═–≡\-]{6,}\s*$")


def is_credit_line(line: str) -> bool:
    """单行是否可能属于卷首声明块（还需结构判定才能删）。"""
    s = (line or "").strip()
    if not s:
        return False
    return bool(_LABEL_RE.match(s) or _MARK_RE.search(s) or _RULE_RE.match(s))


def _line_features(line: str) -> tuple[str | None, int]:
    """返回（字段标签，标记命中次数）。"""
    s = (line or "").strip()
    if not s:
        return None, 0
    m = _LABEL_RE.match(s)
    return (m.group(1) if m else None), (1 if _MARK_RE.search(s) else 0)


def _is_strong_credit_line(line: str) -> bool:
    """无需上下文即可确信属于声明的行（语义标记或分隔线）。

    与 ``is_credit_line`` 的区别：后者还包含裸字段行（如「作者：xxx」），
    只能在成块时删；强标记行可以安全地零散删除。
    """
    s = (line or "").strip()
    if not s:
        return False
    return bool(_MARK_RE.search(s) or _RULE_RE.match(s))


def _collect_block(lines: Sequence[str], start: int, max_lines: int) -> tuple[int, set[str], int]:
    """从 start 收集连续声明行，返回（结束下标, 字段集合, 标记数）。

    块内允许夹空行，但空行后必须仍是声明行，否则立即停止。
    """
    labels: set[str] = set()
    marks = 0
    j = start
    while j < len(lines) and (j - start) < max_lines:
        s = lines[j].strip()
        if not s:
            k = j + 1
            while k < len(lines) and not lines[k].strip():
                k += 1
            if k < len(lines) and is_credit_line(lines[k]):
                j = k
                continue
            break
        if not is_credit_line(s):
            break
        label, mark = _line_features(s)
        if label:
            labels.add(label)
        marks += mark
        j += 1
    return j, labels, marks


def strip_front_credit_block(lines: Sequence[str], *,
                             head_limit: int = 12,
                             max_block_lines: int = 24) -> List[str]:
    """文库8策略：只在章首前若干行识别一个声明块。

    保留章首之前的空行；块内要求「至少 1 个标记 + 至少 1 个字段」，
    且首行带标记或块内至少 2 个不同字段。单行 ``作者：xxx`` 不会触发。
    """
    items = list(lines)
    limit = min(max(0, head_limit), len(items))
    i = 0
    while i < limit:
        if not items[i].strip():
            i += 1
            continue
        if not is_credit_line(items[i]):
            break
        j, labels, marks = _collect_block(items, i, max_block_lines)
        first_has_mark = bool(_MARK_RE.search(items[i]))
        if marks >= 1 and len(labels) >= 1 and (first_has_mark or len(labels) >= 2):
            return items[:i] + items[j:]
        i = j if j > i else i + 1
    return items


def strip_all_credit_blocks(lines: Sequence[str], *,
                            max_block_lines: int = 30,
                            scatter_window: int = 80) -> List[str]:
    """哔哩策略：扫描所有行，删除连续声明块，并清理乱序散落的声明行。

    哔哩的声明常与章节标题同段、从第二行才开始，故不能只查章首。
    第一遍按连续块删除；第二遍针对站点段落乱序导致的「声明行夹在正文里、
    同一句重复出现」做限域清理：仅当开头 ``scatter_window`` 行内出现至少
    2 个强标记行时，才删除该窗口内的强标记行和字段行，正文行原样保留。
    """
    items = list(lines)
    # 强信号必须在第一遍之前统计：连续块会把标记行整块删掉，之后再看
    # 剩余行会误以为没有声明，导致乱序夹在正文里的字段行漏网。
    do_scatter = scatter_window > 0 and sum(
        1 for k in range(min(len(items), scatter_window))
        if _is_strong_credit_line(items[k])
    ) >= 2
    out: List[str] = []
    i = 0
    while i < len(items):
        if not is_credit_line(items[i]):
            out.append(items[i])
            i += 1
            continue
        j, labels, marks = _collect_block(items, i, max_block_lines)
        if (marks >= 1 and len(labels) >= 1) or len(labels) >= 3:
            i = j
        else:
            out.append(items[i])
            i += 1

    # 第二遍：乱序散落清理。要求至少 2 个强信号，避免正文里偶然出现一句
    # 「转自…」就把附近所有「作者：/图源：」误删。
    if do_scatter:
        end = min(len(out), scatter_window)
        cleaned: List[str] = []
        for k, line in enumerate(out):
            if k < end and (_is_strong_credit_line(line)
                            or _LABEL_RE.match(line.strip())):
                continue
            cleaned.append(line)
        out = cleaned
    return out


def strip_credit_block(lines: Sequence[str], *, mode: str = "front",
                       **kwargs) -> List[str]:
    """统一入口。``mode='front'`` 文库8；``mode='all'`` 哔哩。"""
    if mode == "front":
        return strip_front_credit_block(lines, **kwargs)
    if mode == "all":
        return strip_all_credit_blocks(lines, **kwargs)
    raise ValueError(f"unknown credit strip mode: {mode}")
