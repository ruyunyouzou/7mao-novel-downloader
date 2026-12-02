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


def test_traditional_credit_block_removed():
    """繁体录入组声明（轻书架 / acgdmzy / 資訊）整块删除。"""
    html = """<div id="acontent">
    <p>輕之國度×天使動漫錄入組</p><p>插畫：MIKEOU</p>
    <p>譯者：xxx</p><p>圖源：終焉之月</p><p>掃圖：方俱滅</p>
    <p>錄入：方俱滅</p><p>校對：lulu男</p><p>修圖：輕之國度錄入組</p>
    <p>輕書架：https://www.acgdmzy.com</p>
    <p>僅供個人學習交流使用，禁作商業用途</p>
    <p>下載後請在24小時內刪除，LK與TSDM不負擔任何責任</p>
    <p>請尊重翻譯、掃圖、錄入、校對的辛勤勞動</p>
    <p>轉載請保留完整的資訊，否則往後一律禁止</p>
    <p>★正文第一段。</p>
    </div>"""
    out = extract_text(html)
    for mark in (
        "輕之國度", "天使動漫錄入組", "插畫：", "譯者：", "圖源：",
        "掃圖：", "錄入：", "校對：", "修圖：", "acgdmzy", "僅供個人學習",
        "禁作商業用途", "24小時內刪除", "請尊重翻譯", "轉載請保留完整的資訊",
    ):
        assert mark not in out, f"声明未清除：{mark}"
    assert "★正文第一段。" in out


def test_zixun_variant_removed():
    """「转载请保留资讯」与「24小时内删除」简体变体均被清除。"""
    html = """<div id="acontent">
    <p>台版 转自 轻之国度</p><p>作者：镜游</p>
    <p>插画：MIKEOU</p><p>转载请保留资讯</p>
    <p>下载后请在24小时内删除，LK不负担任何责任</p>
    <p>★正文第一段。</p>
    </div>"""
    out = extract_text(html)
    assert "转载请保留资讯" not in out and "24小时内删除" not in out
    assert "★正文第一段。" in out


def test_scattered_credit_lines_removed():
    """真实乱序样本：声明行重复、夹在正文之间，正文必须完整保留。"""
    html = """<div id="acontent">
    <p>台版 转自 轻之国度×天使动漫录入组</p>
    <p>修图：轻国录入组</p><p>作者：赤石赫々</p>
    <p>插画：夜ノみつき</p><p>译者：陈士晋</p><p>简介：</p>
    <p>图源：樱木真乃</p><p>扫图：linpop</p><p>录入：轻国录入组</p>
    <p>穷究魔术之道的究极魔术师提尔，过去曾不为人知地屡次拯救世界。</p>
    <p>译者：陈士晋</p><p>校对：kid</p>
    <p>学园的课程对提尔等同儿戏，他凭着压倒性的魔力吸引全校的瞩目。</p>
    <p>轻之国度：www.lightnovel.cn</p><p>插画：夜ノみつき</p>
    <p>仅供个人学习交流使用，禁作商业用途</p>
    <p>天使动漫：www.tsdm39.net</p>
    <p>下载后请在24小时内删除，LK与TSDM不负担任何责任</p>
    <p>请尊重翻译、扫图、录入、校对的辛勤劳动</p>
    <p>转载请保留完整的资讯，否则往后一律禁止</p>
    <p>简介：</p><p>扫图：linpop</p><p>录入：轻国录入组</p>
    <p>而对于拯救世界到腻的提尔，竟然想利用世界危机来为亚莉耶塔修行！？</p>
    <p>校对：kid</p>
    <p>※黑白插图已内嵌正文※＋点击可查看完整插图，!!注意有剧透＋</p>
    </div>"""
    out = extract_text(html)
    for mark in (
        "台版 转自", "轻之国度", "天使动漫", "修图：", "作者：", "插画：",
        "译者：", "简介：", "图源：", "扫图：", "录入：", "校对：",
        "仅供个人学习", "24小时内删除", "请尊重翻译", "转载请保留完整的资讯",
    ):
        assert mark not in out, f"声明未清除：{mark}"
    assert "穷究魔术之道的究极魔术师提尔" in out
    assert "学园的课程对提尔等同儿戏" in out
    assert "而对于拯救世界到腻的提尔" in out
    assert "※黑白插图已内嵌正文※" in out
