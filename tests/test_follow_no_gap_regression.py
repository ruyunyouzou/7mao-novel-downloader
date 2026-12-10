"""回归测试：追更中途章节失败不得永久丢章。

背景（全功能测试抓到的真 bug）：
    follow_txt 旧实现对失败章节 `continue` 跳过、继续追加后面章节，
    而调用方用线上总章数（r["total"]）推进 last_chapter。若第 3 章抓取
    失败、第 4/5 章成功，last_chapter 会被写成 5，导致第 3 章永久丢失、
    下次追更也不会补 —— 追更本来是为补齐，结果制造了空洞。

修复后契约：
    1. 遇到第一处失败/空正文立即停止追加，本地文件保持「前 N 章连续无跳号」；
    2. 返回 new_total（本地已连续到第几章），调用方据此推进 last_chapter；
    3. 下次追更能从断点补回失败章节。
"""

import contextlib
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import gui.follow_core as fc  # noqa: E402
from gui.qimao_core import BookSource  # noqa: E402


class _MockSource(BookSource):
    source_key = "mock"
    name = "Mock"

    def __init__(self, total=5, fail_at=None):
        self.total = total
        self.fail_at = fail_at
        self.calls = []

    def fetch_catalog(self, bid, s):
        return [{"id": str(i), "title": f"第{i}章", "index": i, "url": ""}
                for i in range(1, self.total + 1)]

    def fetch_detail(self, bid, s):
        return {"title": "追更书"}

    def context(self, bid, s, cb):
        return contextlib.nullcontext(None)

    def chapter_text(self, ctx, ch, s, r):
        self.calls.append(ch["index"])
        if self.fail_at is not None and ch["index"] == self.fail_at:
            raise RuntimeError("模拟网络抖动")
        return f"第{ch['index']}章正文"


def _patch(monkeypatch, src):
    monkeypatch.setattr(fc.core, "book_source_for", lambda _s: src)


def test_follow_stops_before_failed_chapter(monkeypatch):
    """第 3 章失败 → 只追加 1、2 章，new_total=2，不写第 4/5 章。"""
    src = _MockSource(total=5, fail_at=3)
    _patch(monkeypatch, src)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "book.txt")
    open(path, "w", encoding="utf-8").write("")

    rec = {"book_id": "m1", "source": "qimao", "last_chapter": 0, "format": "txt"}
    r = fc.follow_txt(rec, path)

    content = open(path, encoding="utf-8").read()
    assert "第1章正文" in content and "第2章正文" in content
    assert "第3章正文" not in content
    assert "第4章正文" not in content, "失败后不得跳过继续写后面的章（会造成跳号）"
    assert "第5章正文" not in content
    assert r["appended"] == 2
    assert r["new_total"] == 2, "new_total 必须是本地连续到的章数，不是线上总数"
    assert r["total"] == 5
    assert "失败" in r["message"]


def test_follow_retries_failed_chapter_next_time(monkeypatch):
    """下次追更能从断点补回失败章节。"""
    src = _MockSource(total=5, fail_at=3)
    _patch(monkeypatch, src)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "book.txt")
    open(path, "w", encoding="utf-8").write("")

    rec = {"book_id": "m1", "source": "qimao", "last_chapter": 0, "format": "txt"}
    r1 = fc.follow_txt(rec, path)
    assert r1["new_total"] == 2

    # 第二次追更：站点恢复，从第 3 章继续
    src.fail_at = None
    rec2 = dict(rec, last_chapter=r1["new_total"])
    r2 = fc.follow_txt(rec2, path)
    content = open(path, encoding="utf-8").read()
    for i in range(1, 6):
        assert f"第{i}章正文" in content, f"第{i}章应最终补回"
    assert r2["new_total"] == 5


def test_follow_empty_text_stops(monkeypatch):
    """正文为空也按失败处理，不推进 last_chapter。"""
    src = _MockSource(total=3, fail_at=None)
    orig = src.chapter_text

    def empty_at_2(ctx, ch, s, r):
        if ch["index"] == 2:
            return ""
        return orig(ctx, ch, s, r)

    monkeypatch.setattr(src, "chapter_text", empty_at_2)
    _patch(monkeypatch, src)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "book.txt")
    open(path, "w", encoding="utf-8").write("")
    rec = {"book_id": "m1", "source": "qimao", "last_chapter": 0, "format": "txt"}
    r = fc.follow_txt(rec, path)
    assert r["new_total"] == 1
    assert "第1章正文" in open(path, encoding="utf-8").read()


def test_follow_all_success_advances_to_total(monkeypatch):
    """全部成功时 new_total == total，正常推进。"""
    src = _MockSource(total=4, fail_at=None)
    _patch(monkeypatch, src)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "book.txt")
    open(path, "w", encoding="utf-8").write("")
    rec = {"book_id": "m1", "source": "qimao", "last_chapter": 0, "format": "txt"}
    r = fc.follow_txt(rec, path)
    assert r["new_total"] == 4
    assert r["total"] == 4
    assert r["appended"] == 4
