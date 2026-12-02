# -*- coding: utf-8 -*-
"""共享卷首清洗规则单元测试：简繁变体、误删防护、两种扫描策略。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.credit_clean import (  # noqa: E402
    is_credit_line,
    strip_all_credit_blocks,
    strip_credit_block,
    strip_front_credit_block,
)


def test_is_credit_line_variants():
    """字段标签、免责声明、域名、分隔线的简繁变体都应识别。"""
    assert is_credit_line("插畫：MIKEOU")
    assert is_credit_line("譯者：xxx")
    assert is_credit_line("錄入：方俱滅")
    assert is_credit_line("校對：lulu男")
    assert is_credit_line("轉載請保留完整的資訊")
    assert is_credit_line("輕書架：https://www.acgdmzy.com")
    assert is_credit_line("http://www.light-novel.us")
    assert is_credit_line("————————————————")


def test_is_credit_line_no_false_positive():
    """正文里的 URL、语气破折号、单行字段都不直接等于声明行。"""
    assert not is_credit_line("他打开了 www.example.com 这个网站。")
    assert not is_credit_line("「该死————————————————！」")
    assert not is_credit_line("这是一段普通正文。")


def test_front_mode_requires_credit_mark():
    """文库8策略：纯字段块（无标记）保留，哪怕字段很多。"""
    lines = [
        "作者：我",
        "图源：网络",
        "扫图：某人",
        "修图：某人",
        "正文开始。",
    ]
    assert strip_front_credit_block(lines) == lines


def test_all_mode_allows_many_fields():
    """哔哩策略：全文扫描，3 个以上字段也可判定为声明块。"""
    lines = [
        "作者：我",
        "图源：网络",
        "扫图：某人",
        "正文开始。",
    ]
    assert strip_all_credit_blocks(lines) == ["正文开始。"]


def test_dispatch_modes():
    """统一入口按 mode 分派到两种策略。"""
    lines = ["台版 转自 轻之国度", "录入：xxx", "正文。"]
    assert strip_credit_block(lines, mode="front") == ["正文。"]
    assert strip_credit_block(lines, mode="all") == ["正文。"]


def test_new_field_labels_and_marks():
    """扩采样本中新增的字段标签、分隔线与声明标题。"""
    for line in (
        "書名：如果明天，這個世界就會終結",
        "原著：西尾维新",
        "机械设计：I-IV",
        "项目统筹：咕嚕沫沫",
        "第一校对：早喵喵",
        "第二校对：化妝包包",
        "美工：汐羽",
        "文本检查：qq喵",
        "简介：",
        "≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡",
        "【录入/翻译信息】",
        "不可修改文本档，转载请务必保留资讯",
        "轻之国度自录组录入",
    ):
        assert is_credit_line(line), line
