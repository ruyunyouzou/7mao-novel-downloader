# -*- coding: utf-8 -*-
"""回归：统计页「阅读」口径不得把「打开一本书」当成「读了一次」。

``read_history`` 每次 ``open_book`` 才写一条（``action="open"``），同一本书
翻 30 章也只有 1 条记录。旧实现把这 30 条里的 1 条直接当作「阅读次数」，
用户看到「阅读 1」而自己明明读了一下午。
"""
import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from gui.stats_core import build_stats


class _Store:
    def __init__(self, history, progress=None, shelf=None):
        self._h = history
        self._p = progress or []
        self._s = shelf or []

    def read_history_all(self):
        return self._h

    def progress_all(self):
        return self._p

    def shelf_all(self):
        return self._s


def test_阅读次数按章节而非打开书计算():
    history = [
        {"title": "A", "chapter_index": 0, "time": "2026-12-10 10:00:00"},
        {"title": "A", "chapter_index": 12, "time": "2026-12-10 11:00:00"},
        {"title": "B", "chapter_index": 3, "time": "2026-12-09 09:00:00"},
    ]
    s = build_stats(_Store(history))
    assert s["book_opens"] == 3, "三本书各打开一次"
    assert s["chapter_opens"] == 1 + 13 + 4, "章节口径应累计到 18"


def test_章节号缺失或脏值不会让统计崩():
    history = [
        {"title": "A"},
        {"title": "B", "chapter_index": "abc"},
        {"title": "C", "chapter_index": None},
        {"title": "D", "chapter_index": "5"},
        "不是字典",
    ]
    s = build_stats(_Store(history))
    # 非字典条目被丢弃，剩下 4 条：缺字段/脏值/None 都按 0 章算（+1 次打开），
    # "5" 这种合法数字串按 5 算（+6）。
    assert s["chapter_opens"] == 1 + 1 + 1 + 6


def test_空历史两个口径都是0():
    s = build_stats(_Store([]))
    assert s["book_opens"] == 0 and s["chapter_opens"] == 0


def test_视图优先用章节口径():
    import re
    src = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "src", "gui", "views", "stats_view.py")
    code = open(src, encoding="utf-8").read()
    assert "chapter_opens" in code, "统计卡应优先展示章节打开次数"
    assert re.search(r"chapter_opens[^\n]*read_events", code), \
        "缺少 chapter_opens 时要回落到 read_events，不能直接 KeyError"


# ---------------------------------------------------------------- 脏数据

def test_非法日期不虚增活跃天数():
    """'garbage' / '' / None 都不该被当成日期。"""
    history = [
        {"title": "A", "time": "2026-12-10 10:00:00"},
        {"title": "B", "time": "garbage"},
        {"title": "C", "time": ""},
        {"title": "D", "time": None},
        {"title": "E", "time": "2026-13-45 99:99:99"},
    ]
    s = build_stats(_Store(history))
    assert s["active_days"] == 1, "只有一条真实日期，活跃天数必须是 1"


def test_未来日期不算活跃():
    history = [{"title": "A", "time": "2099-01-01 10:00:00"}]
    s = build_stats(_Store(history))
    assert s["active_days"] == 0


def test_负数字数不计入累计():
    shelf = [{"words_num": -100}, {"words_num": 5}, {"words_num": "1.2亿"}]
    s = build_stats(_Store([], shelf=shelf))
    assert s["total_words"] == 5 + 120000000


def test_非字典条目不会让统计白屏():
    s = build_stats(_Store(["坏数据", {"title": "A"}],
                           progress=["坏"], shelf=[None, {"words_num": "1万"}]))
    assert s["book_opens"] == 1
    assert s["shelf_books"] == 1
    assert s["total_words"] == 10000


def test_中文数字字数要解析成整数():
    """「十二万字」曾因正则只认 [\\d.] 被算成 0，「一万二」曾被算成 10002。

    中文计数的三类位置语义必须都正确：数字+单位=乘法、数字+更小单位=累加、
    数字+裸数字=按位累加（「十二」=12，「一万二」=12000）。
    """
    from gui.stats_core import _words_to_int
    cases = {
        "一万字": 10000, "十二万字": 120000, "十九万": 190000,
        "十万字": 100000, "一万二": 12000, "两千三百字": 2300,
        "一百零八字": 108, "一千零一十": 1010, "三千字": 3000,
        "五百字": 500, "两百字": 200, "一亿两千万字": 120000000,
        "三亿": 300000000,
    }
    for text, want in cases.items():
        assert _words_to_int(text) == want, f"{text} 应为 {want}，实际 {_words_to_int(text)}"


def test_中文数字字数会计入累计():
    shelf = [{"words_num": "十二万字"}, {"words_num": "一万二"}]
    s = build_stats(_Store([], shelf=shelf))
    assert s["total_words"] == 120000 + 12000


def test_阅读历史章节号为无穷不白屏():
    """fuzz 发现：read_history 里 chapter_index=Infinity 让统计页整页崩溃。

    磁盘数据外部可写（手工编辑/同步工具），build_stats 必须有兜底。
    """
    history = [
        {"title": "书A", "chapter_index": float("inf"), "time": "2026-01-01 10:00:00"},
        {"title": "书B", "chapter_index": float("-inf"), "time": "2026-01-02 10:00:00"},
        {"title": "书C", "chapter_index": float("nan"), "time": "2026-01-03 10:00:00"},
        {"title": "书D", "chapter_index": "Infinity", "time": "2026-01-04 10:00:00"},
        {"title": "书E", "chapter_index": 7, "time": "2026-01-05 10:00:00"},
    ]
    s = build_stats(_Store(history))
    # 4 个脏值归一为 0 后各 +1 = 4，正常值 7 +1 = 8，合计 12
    assert s["chapter_opens"] == 12
    assert s["read_events"] == 5
