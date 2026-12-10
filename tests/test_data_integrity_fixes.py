"""数据完整性回归：字数解析单位、文件名长度、TXT 章节切分。

这三处都是「静默出错」型缺陷——不报错、不弹窗，只是数据默默错了，
用户很难归因到具体功能。
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ------------------------------------------------------------ 字数解析单位


@pytest.mark.parametrize("raw,expected", [
    ("536万字", 5360000),
    ("120.5万", 1205000),
    ("1.2亿字", 120000000),
    ("3.5亿", 350000000),
    ("2亿", 200000000),
    ("1234字", 1234),
    ("1,234", 1234),
    ("1,306万字", 13060000),
    ("约2万字", 20000),
    ("27597", 27597),
    ("未知", 0),
    ("", 0),
    (None, 0),
    (12345, 12345),
])
def test_字数解析覆盖亿万千分位(raw, expected):
    """原实现只认「万」不认「亿」，'1.2亿字' 被解析成 1（差 8 个数量级）。"""
    from gui.stats_core import _words_to_int

    assert _words_to_int(raw) == expected


def test_字数解析不把亿当成万():
    from gui.stats_core import _words_to_int

    assert _words_to_int("1.2亿字") > _words_to_int("1.2万字")


# ------------------------------------------------------------ 文件名截断


def test_超长书名被截断且能真正写盘(tmp_path):
    """文件名有字节上限，超长书名会让 open() 抛 File name too long。

    用户侧表现是「下载到一半莫名失败、没有任何提示」，很难定位。
    """
    from gui.qimao_core import sanitize_filename

    name = sanitize_filename("长" * 300)
    assert name, "截断后不能为空"
    assert len(name.encode("utf-8")) <= 200
    path = tmp_path / (name + ".epub")
    path.write_bytes(b"x")  # 不抛异常即通过
    assert path.exists()


def test_截断不切断多字节字符():
    from gui.qimao_core import sanitize_filename

    name = sanitize_filename("a" + "中" * 200)
    # 能完整编解码即说明没有半个字符
    assert name.encode("utf-8").decode("utf-8") == name


def test_文件名不以点或空格结尾():
    """Windows 不允许文件名以 . 或空格结尾。"""
    from gui.qimao_core import sanitize_filename

    assert not sanitize_filename("书名...").endswith(".")
    assert not sanitize_filename("书名   ").endswith(" ")


def test_仍拦截路径穿越():
    from gui.qimao_core import sanitize_filename

    got = sanitize_filename("..\\..\\etc\\passwd")
    assert "\\" not in got and "/" not in got


def test_非法字符仍被替换():
    from gui.qimao_core import sanitize_filename

    got = sanitize_filename('非法/字符:测试*?<>|')
    assert not any(c in got for c in '<>:"/\\|?*')


# ------------------------------------------------------------ 章节切分


@pytest.fixture(scope="module")
def reader():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from gui.views.reader_view import ReaderView
    from gui.datastore import DataStore

    return ReaderView(DataStore())


def _write(tmp_path, name, content):
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return str(p)


def test_单章长文保留真实章节标题(reader, tmp_path):
    """曾经 len(chapters)<=1 就把已识别的单章丢掉重切成"第 N 节"。"""
    p = _write(tmp_path, "a.txt", "第一章 唯一的一章\n" + "内容。" * 2000)
    chs = reader._parse_txt(p)
    assert len(chs) == 1
    assert chs[0]["title"] == "第一章 唯一的一章"


def test_只有标题没有正文的章节要保留(reader, tmp_path):
    """曾用 cur_title and cur_lines 判断，这类章节被整章丢弃。"""
    p = _write(tmp_path, "b.txt", "第一章 全剧终")
    chs = reader._parse_txt(p)
    assert len(chs) == 1
    assert chs[0]["title"] == "第一章 全剧终"


def test_完全无章节标记时才按长度切节(reader, tmp_path):
    p = _write(tmp_path, "c.txt", "没有任何章节标记的正文\n" * 1000)
    chs = reader._parse_txt(p)
    assert len(chs) > 1
    assert chs[0]["title"].startswith("第 1 节")


def test_正常多章切分不受影响(reader, tmp_path):
    p = _write(tmp_path, "d.txt", "第一章 A\n正文A\n第二章 B\n正文B\n")
    chs = reader._parse_txt(p)
    assert [c["title"] for c in chs] == ["第一章 A", "第二章 B"]


def test_空文件返回空列表不崩(reader, tmp_path):
    p = _write(tmp_path, "e.txt", "")
    assert reader._parse_txt(p) == []
