"""
本地阅读统计：基于 read_history / progress / shelf 数据做聚合，纯本地计算。

提供：
- 总览：阅读次数、在读书籍数、书架书籍数、累计字数（估算）
- 按日阅读次数（近 N 天）
- 按书阅读次数排行
- 阅读进度分布（未读/在读/读完）
"""

from __future__ import annotations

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
    try:
        if isinstance(value, bool):
            return int(value)
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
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
