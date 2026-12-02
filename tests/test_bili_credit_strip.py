# -*- coding: utf-8 -*-
"""哔哩轻小说「转载信息 / 录入组声明」清除回归测试。

覆盖：
- 独立 <p> 段落形式的声明块（站点真实结构）被整体删除；
- <br> 同段形式的声明块被删除；
- 正文、章节标题、简介完整保留；
- 正文里偶然的单行「作者：xxx」、网址、语气破折号不被误删；
- strip_credit=False 时保留声明（可控开关）。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402

from gui.bili_core.restore import extract_text, strip_credit_block  # noqa: E402


CREDIT_MARKS = [
    "台版 转自", "轻之国度：", "仅供个人学习", "24小时内删除",
    "下载后请在24小时", "转载请保留信息", "录入：", "校对：",
    "插画：", "译者：", "扫图：", "SOSG论坛", "www.sosg.net",
    "www.light-novel.us", "二校：", "排版：", "禁作商业用途",
]


def test_independent_p_credit_block_removed():
    """站点真实结构：每条声明是独立 <p>，声明块应整体删除。"""
    html = """<div id="acontent">
    <p>台版 转自 SOSG小说</p><p>作者：石踏一荣</p>
    <p>插画：みやま零</p><p>译者：kazano</p>
    <p>录入：千木咲音 镜hinata</p><p>校对：千木咲音 镜hinata</p>
    <p>二校：watashi101</p><p>排版：watashi101</p>
    <p>SOSG论坛：www.sosg.net</p>
    <p>仅供个人学习交流使用，禁作商业用途</p>
    <p>下载后请在24小时内删除，SOSG不负担任何责任</p>
    <p>请尊重翻译、扫图、录入、校对的辛勤劳动，转载请保留信息</p>
    <p>————————————————</p>
    <p>【内容简介】</p>
    <p>★这是正文第一段。</p>
    <p>我，兵藤一诚是个普通高中生。</p>
    </div>"""
    out = extract_text(html)
    assert not [m for m in CREDIT_MARKS if m in out], f"声明未清除：{out}"
    assert "【内容简介】" in out and "★这是正文第一段。" in out
    assert "兵藤一诚" in out


def test_br_credit_block_removed():
    """同段 <br> 形式的声明块也应删除，章节标题保留。"""
    html = """<div id="acontent">
    <p>恶魔高校DxD 1 旧校舍的恶魔<br>插图<br>台版 转自 轻之国度<br>
    作者：长月达平<br>插画：大冢真一郎<br>译者：黄盈琪<br>扫图：xfw95<br>
    录入：xfw95<br>校对：饺子欣露子<br>轻之国度：www.light-novel.us<br>
    仅供个人学习交流使用<br>下载后请在24小时内删除，LK不负担任何责任<br>
    请尊重翻译、扫图、录入，转载请保留信息</p>
    <p>★这是正文第一段。</p><p>他睁开眼睛。</p>
    </div>"""
    out = extract_text(html)
    assert not [m for m in CREDIT_MARKS if m in out], f"声明未清除：{out}"
    assert "恶魔高校DxD 1 旧校舍的恶魔" in out, "章节标题应保留"
    assert "★这是正文第一段。" in out and "他睁开眼睛。" in out


def test_credit_line_detection():
    """声明行识别：字段标签 / 站点标记 / 分隔线。"""
    from gui.bili_core.restore import _is_credit_line
    assert _is_credit_line("作者：石踏一荣")
    assert _is_credit_line("二校：watashi101")
    assert _is_credit_line("SOSG论坛：www.sosg.net")
    assert _is_credit_line("台版 转自 轻之国度")
    assert _is_credit_line("仅供个人学习交流使用，禁作商业用途")
    assert _is_credit_line("————————————————")
    assert not _is_credit_line("我，兵藤一诚是个高中生。")


def test_no_false_positive_on_prose():
    """正文里偶然的单行标注、网址、语气破折号不得误删。"""
    lines = [
        "作者：某某某",          # 单行，缺标记，保留
        "这是正文内容。",
        "他打开了 www.example.com 这个网站。",
        "「该死————————————————！」",
        "另一段正文。",
    ]
    assert strip_credit_block(lines) == lines


def test_pure_prose_untouched():
    assert strip_credit_block(["他睁开眼睛。", "窗外下着雨。"]) == [
        "他睁开眼睛。", "窗外下着雨。"]


def test_strip_credit_can_be_disabled():
    """strip_credit=False 时保留声明（可控开关）。"""
    html = """<div id="acontent">
    <p>台版 转自 SOSG小说</p><p>作者：石踏一荣</p>
    <p>仅供个人学习交流使用，禁作商业用途</p>
    <p>★正文第一段。</p>
    </div>"""
    out = extract_text(html, strip_credit=False)
    assert "台版 转自" in out and "仅供个人学习" in out
