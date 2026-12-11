"""
本地阅读统计：基于 read_history / progress / shelf 数据做聚合，纯本地计算。

提供：
- 总览：阅读次数、在读书籍数、书架书籍数、累计字数（估算）
- 按日阅读次数（近 N 天）
- 按书阅读次数排行
- 阅读进度分布（未读/在读/读完）
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Dict, List


def _to_percent(value: Any) -> float:
    """安全地把进度值转为 0-100 浮点，脏数据返回 0。"""
    try:
        return float(str(value or "0").rstrip("%").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value: Any, default: int = 0) -> int:
    """安全转整数（read_history 里 chapter_index 可能缺失或为脏值）。"""
    if isinstance(value, float) and not math.isfinite(value):
        # Infinity/NaN 来自被手工或同步工具写脏的 read_history.json；
        # int(inf) 抛 OverflowError 会让整个统计页白屏。
        return default
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            f = float(str(value).strip())
            return int(f) if math.isfinite(f) else default
        except (TypeError, ValueError, OverflowError):
            return default


def _parse_day(time_str: Any) -> str:
    """从 '2026-11-23 16:00:00' 提取 '2026-11-23'；解不出合法日期时返回空串。

    历史缺陷（静默错数字）：原实现只做 ``s[:10]``，于是 'garbage'、''、None
    都会各自变成一个"日期"键，**「活跃天数」被虚高**——实测 5 条脏记录
    被算成 4 个活跃日，而真实只有 1 天。这里改为严格校验，且不把未来日期
    算作活跃（统计窗口只到"今天"）。
    """
    s = str(time_str or "").strip()
    if len(s) < 10:
        return ""
    day = s[:10]
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return ""
    return parsed.strftime("%Y-%m-%d")


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _cn_number(text: str) -> "int | None":
    """解析「十二万字」「两千三百字」「一万二」「一亿两千万字」，解不出返回 None。

    历史缺陷（静默错数字）：``_words_to_int`` 的正则只认 ``[\\d.]+``，
    所以「十二万字」被解析成 **0**——书架里这类书的字数在统计页凭空蒸发。

    规则（与中文计数习惯一致）：
    - 一级单位「亿」「万」切段，高位段整体乘对应量级；
    - 低位段（千/百/十/个）按位累加；
    - 低位段末尾**裸数字**按更低一级的量级处理：「一万二」=12000。
    小数形式（"1.2万"）不走本函数。

    历史缺陷（静默错数字，第二次）：截取用的 ``(亿|万|千|百|十|字)`` 会把
    「十二万」截成「十」、「十九万」截成「十」、「一万二」截成「一万」——
    量级单位被当成终止符，数字小 10~10000 倍。正确做法是先按最大连续中文
    数字串整体切出，再交给 ``_cn_segments``。
    """
    import re
    if not re.search(r"[零〇一二两三四五六七八九十百千]", text):
        return None
    # 整串截取：从第一个中文数字字符起，一直吃到不再属于数字字符集为止
    m = re.search(r"[零〇一二两三四五六七八九十百千万亿]+", text)
    if not m:
        return None
    seg = m.group(0)
    # 纯量级开头没有意义（「万字」），至少要有一个数位或「十」（十=10）
    if not re.search(r"[零〇一二两三四五六七八九十万亿]", seg):
        return None
    return _cn_segments(seg)


def _cn_segments(seg: str) -> "int | None":
    """把已抽取的中文数字串（如 '一亿两千万'）换算成整数。

    中文计数有三类位置语义，混用就会静默错数：

    - **数字后紧跟单位** → 乘法：「三千」=3×1000；
    - **数字后紧跟更小的单位** → 位值累加：「一千零一十」=1000+10；
    - **数字后紧跟裸数字** → 位值累加而非拼接：「十二」=10+2，
      「十九」=10+9，「一万二」=10000+2000（裸尾按低一级量级）。

    历史缺陷：早期实现用 ``num = digit`` 覆盖，于是「十二」变成「一十」+「二」
    里 num 被最后一个数位覆盖成 2 → 2×10 = 20；后来用 ``num*10+digit`` 拼接，
    又让「一万二」变成 10002。两者都不是中文习惯。
    """

    def parse_units(part: str) -> "int | None":
        """千/百/十/个 的位值累加（不含裸尾量级语义）。"""
        acc = 0         # 已确认的位值之和
        pending = None  # 刚读到的数位，等着看后面跟什么
        for ch in part:
            if ch in _CN_DIGITS:
                if pending is not None:
                    # 两个数位相邻，按位累加而非拼接：「十二」= 10+2
                    acc += pending
                pending = _CN_DIGITS[ch]
            elif ch in _CN_UNITS:
                acc += (1 if pending is None else pending) * _CN_UNITS[ch]
                pending = None
            else:
                return None
        if pending is None:
            return acc
        return acc + pending

    def parse_head(part: str) -> "int | None":
        """「万/亿」前面的那一段，例如「十二」「九」「一亿两千」。

        这里**没有**裸尾量级语义：末尾裸数字就是普通个位（「十二」=12）。
        """
        if not part:
            return 1  # 「万字」「万」当作 1 万
        return parse_units(part)

    acc = 0
    rest = seg
    has_wan = "万" in seg
    for unit_ch, unit_val in (("亿", 100000000), ("万", 10000)):
        if unit_ch in rest:
            head, rest = rest.split(unit_ch, 1)
            head_val = parse_head(head)
            if head_val is None:
                return None
            acc += head_val * unit_val
    if not rest:
        return acc if acc > 0 else None
    # 「一万二」：万后面直接跟裸数字，该裸数按千计；带单位（千/百/十）时按位正常算
    if has_wan and rest[-1] in _CN_DIGITS and not any(u in rest for u in _CN_UNITS):
        low = parse_units(rest[:-1])
        if low is None:
            return None
        return (acc + low + _CN_DIGITS[rest[-1]] * 1000) or None
    low = parse_units(rest)
    if low is None:
        return None
    acc += low
    return acc if acc > 0 else None


def _words_to_int(value: Any) -> int:
    """把 '536万字' / '1.2亿字' / '120.5万' / 1234 / '1,234' 解析为字数整数。

    历史缺陷：原实现只认「万」不认「亿」，且不处理千分位逗号——
    '1.2亿字' 被解析成 1（差 8 个数量级）、'1,234' 被解析成 1，
    统计页「累计字数」因此严重偏小。七猫/文库8 的超长连载常用「亿」。
    """
    if isinstance(value, (int, float)):
        # 负数 / NaN / Inf 都是脏值：原实现直接 int() 会让「累计字数」变小甚至抛异常
        try:
            if value != value or value in (float("inf"), float("-inf")):
                return 0
            return max(0, int(value))
        except (ValueError, OverflowError):
            return 0
    s = str(value or "")
    import re
    # 中文数字 + 万/亿（"十二万字"）：正则只认 [\d.]，会静默返回 0
    cn = _cn_number(s)
    if cn is not None:
        return cn
    # 去掉千分位逗号（只删数字之间的，避免影响其它字符）
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    m = re.search(r"([\d.]+)\s*(亿|万)", s)
    if m:
        try:
            num = float(m.group(1))
        except ValueError:
            return 0
        unit = 100000000 if m.group(2) == "亿" else 10000
        return int(num * unit)
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else 0


def build_stats(store) -> Dict[str, Any]:
    """聚合所有统计数据。"""
    # 三个来源都来自磁盘，条目可能是旧版本残留或手工编辑留下的非字典值。
    # 先过滤掉，否则统计页整页白屏（用户只看到"统计打不开"）。
    read_history = [h for h in (store.read_history_all() or []) if isinstance(h, dict)]
    progress = [p for p in (store.progress_all() or []) if isinstance(p, dict)]
    shelf = [e for e in (store.shelf_all() or []) if isinstance(e, dict)]

    # 按日阅读次数（近 14 天）。_parse_day 已过滤非法日期，空串丢弃。
    today = datetime.now()
    today_str = today.strftime("%Y-%m-%d")
    day_counts: Counter = Counter(
        d for d in (_parse_day(h.get("time")) for h in read_history) if d)
    daily: List[Dict[str, Any]] = []
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        daily.append({"day": d, "count": int(day_counts.get(d, 0))})

    # 按书阅读次数排行
    book_counts: Counter = Counter(h.get("title", "") for h in read_history if h.get("title"))
    top_books = [{"title": t, "count": c} for t, c in book_counts.most_common(10)]

    # 进度分布
    total_words = sum(_words_to_int(e.get("words_num", "")) for e in shelf)
    finished = sum(1 for p in progress if _to_percent(p.get("percent", 0)) >= 99)
    reading = sum(1 for p in progress if 0 < _to_percent(p.get("percent", 0)) < 99)

    # 「阅读」次数口径：read_history 每次打开一本书才写一条（action=open），
    # 因此同一本书翻 30 章也只算 1 次。卡片标题是「阅读」，旧实现直接把
    # 条数当次数展示，用户会觉得「我明明读了很多次」。这里给出「打开书次」
    # 与「打开章节次」两个口径，视图取后者做展示（无数据时回落到前者）。
    chapter_opens = sum(max(0, _as_int(h.get("chapter_index"), 0)) + 1
                        for h in read_history if isinstance(h, dict))

    return {
        "read_events": len(read_history),
        "book_opens": len(read_history),
        "chapter_opens": chapter_opens,
        "reading_books": len(progress),
        "shelf_books": len(shelf),
        "finished_books": finished,
        "in_progress": reading,
        "total_words": total_words,
        "daily": daily,
        "top_books": top_books,
        # 未来日期（系统时钟回拨过、同步工具写错年份）不算活跃日
        "active_days": len([d for d, c in day_counts.items() if c > 0 and d <= today_str]),
    }
