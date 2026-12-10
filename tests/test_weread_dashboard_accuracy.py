# -*- coding: utf-8 -*-
"""回归：微信读书仪表盘不得把「没拿到数据」显示成「数据是 0」。

三个缺陷都属于「界面看着正常、数字其实是错的」：

1. ``readStat`` 的 counts 去做「去掉末尾单位」，不校验单位是否与统计项匹配。
   「读过」的单位是「本」、「笔记」是「条」；一旦服务端给别的口径
   （"1.2万本"），就会得到 "1.2万" 再被 UI 拼上「本」，变成「读过 1.2万本」。
2. ``fmt_hours`` / ``clean_count`` 用 ``rstrip("0")`` 去掉整数末尾的 ".0"，
   副作用是把数值 0 本身整串吃掉：0 秒 → ""，卡片渲染成空白而不是「0」。
3. 顶层 4 个接口全部失败（Key 失效 / 网关 5xx）时，``errors`` 非空但界面只在
   状态栏打一行黄色提示，主标题仍写「✓ 已同步微信读书阅读数据」，
   下面每张卡都是 0 —— 用户会以为真的没读过书。
"""
import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gui.weread_core import build_dashboard, WeReadError


class _Client:
    """按需拼装的假网关客户端。"""

    def __init__(self, readdata=None, shelf=None, notebooks=None):
        self._readdata = readdata or (lambda mode: {})
        self._shelf = shelf if shelf is not None else (
            lambda: {"books": [], "albums": [], "total": 0})
        self._notebooks = notebooks if notebooks is not None else (
            lambda: {"books": [], "total": 0})

    def get_readdata(self, mode="overall", base_time=0):
        return self._readdata(mode)

    def get_shelf(self):
        return self._shelf()

    def get_notebooks(self):
        return self._notebooks()


def _stats(**kw):
    return build_dashboard(_Client(**kw))["stats"]


def _by_label(stats):
    return {row[0]: row[1] for row in stats}


# ---------------------------------------------------------------- readStat

def test_读过带万单位被换算成整数():
    got = _by_label(_stats(readdata=lambda m: {} if m == "weekly" else {
        "readStat": [{"stat": "读过", "counts": "1.2万本"}], "readDays": 1}))
    assert got["读过"] == "12000"


def test_统计项单位不符时不显示错误数字():
    got = _by_label(_stats(readdata=lambda m: {} if m == "weekly" else {
        "readStat": [{"stat": "笔记", "counts": "5本"}], "readDays": 1}))
    assert got["笔记"] == "—", "单位不符必须放弃显示，不能拼成「5条」"


def test_非计数字段不进数字卡():
    data = build_dashboard(_Client(readdata=lambda m: {} if m == "weekly" else {
        "readStat": [{"stat": "关键词", "counts": "文学;小说"}], "readDays": 1}))
    labels = [row[0] for row in data["stats"]]
    assert labels == ["累计阅读", "阅读天数", "读过", "读完", "笔记", "日均阅读"]
    assert all(row[1] for row in data["stats"]), "任何卡片都不应出现空串"


def test_重复统计项取第一条():
    got = _by_label(_stats(readdata=lambda m: {} if m == "weekly" else {
        "readStat": [{"stat": "读过", "counts": "104本"},
                     {"stat": "读过", "counts": "999本"}], "readDays": 1}))
    assert got["读过"] == "104"


# ---------------------------------------------------------------- 零值

def test_零小时显示为0而不是空白():
    got = _by_label(_stats(readdata=lambda m: {} if m == "weekly" else {
        "totalReadTime": 0, "dayAverageReadTime": 0, "readDays": 0}))
    assert got["累计阅读"] == "0"
    assert got["日均阅读"] == "0"


def test_小时小数末尾零被正确去掉():
    got = _by_label(_stats(readdata=lambda m: {} if m == "weekly" else {
        "totalReadTime": 2 * 3600, "readDays": 1}))
    assert got["累计阅读"] == "2"


# ---------------------------------------------------------------- 全失败

def _boom(*_a, **_k):
    raise WeReadError("Key 已失效（errcode 401）")


def test_全部接口失败时标记全失败():
    data = build_dashboard(_Client(readdata=_boom, shelf=_boom, notebooks=_boom))
    assert sorted(data["failed_keys"]) == ["notebook", "overall", "shelf", "week"]
    assert data["total_keys"] == 4
    assert len(data["errors"]) == 4


def test_部分接口失败只标记对应键():
    data = build_dashboard(_Client(
        readdata=_boom, shelf=_boom,
        notebooks=lambda: {"books": [], "total": 0}))
    assert sorted(data["failed_keys"]) == ["overall", "shelf", "week"]


def test_全部成功时没有失败标记():
    data = build_dashboard(_Client())
    assert data["failed_keys"] == []
    assert data["errors"] == []


def test_全失败状态栏不得显示已同步():
    """视图层：failed_keys 覆盖全部顶层接口时必须走 sync_failed 分支。"""
    import re
    src = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "src", "gui", "views", "weread_view.py")
    code = open(src, encoding="utf-8").read()
    body = code[code.index("def _on_dashboard_done"):]
    body = body[: body.index("def _refresh_last_sync")]
    assert "failed_keys" in body, "必须读取 failed_keys 判断是否整体失败"
    # sync_failed 分支要出现在 synced 之前，且带 return 阻断后续
    assert re.search(r"weread\.sync_failed[\s\S]*?return", body), \
        "整体失败时应显示同步失败并提前返回，不能继续写「已同步」"
