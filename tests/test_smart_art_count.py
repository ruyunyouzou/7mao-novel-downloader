# -*- coding: utf-8 -*-
"""智能选题数量与体积回归测试（离线）。

用户要求把智能选题的题图从 40 张降到 25 张、尾图从 100 张降到 35 张，
以控制 EPUB 体积（此前 100 张尾图 ≈ 140MB，整本 EPUB 达 245MB 导不进
微信读书）。本文件锁定：
1. 常量值 = 25 / 35；
2. 题图智能池含全部 7 神明、总数 25；尾图池 35；
3. 三语 i18n 文案中的数字与常量一致（避免界面写死旧数字误导用户）；
4. 1340 章整池轮换时，嵌入图片总体积低于 100MB（保证可导入）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gui import chapter_hero as ch  # noqa: E402
from gui import i18n  # noqa: E402


SEED = "我和软萌女友的恋爱日常"


def test_count_constants():
    assert ch.SMART_HERO_COUNT == 25
    assert ch.SMART_TAIL_COUNT == 35
    assert ch.SMART_GOD_COUNT == 7


def test_hero_pool_all_gods_and_total():
    hero = ch.available_heroes(ch.HERO_LIBRARY)
    pool = ch.smart_hero_pool(SEED, hero)
    assert len(pool) == ch.SMART_HERO_COUNT
    gods = [a for a in pool if a.get("group") in ch.GOD_GROUPS]
    assert len(gods) == 7, f"7 张神明必须全含，实际 {len(gods)}"


def test_tail_pool_size():
    tail = ch.available_heroes(ch.TAIL_LIBRARY)
    pool = ch.smart_tail_pool(SEED, tail)
    assert len(pool) == ch.SMART_TAIL_COUNT


def test_i18n_numbers_match_constants():
    hint_zh = i18n.TRANSLATIONS["zh_CN"]["set.epub_smart_art_hint"]
    assert "25 张" in hint_zh and "35 张" in hint_zh
    assert "40 张" not in hint_zh and "100 张" not in hint_zh

    tip_zh = i18n.TRANSLATIONS["zh_CN"]["set.epub_smart_art_tip"]
    assert "25 张" in tip_zh and "35 张" in tip_zh

    hint_en = i18n.TRANSLATIONS["en_US"]["set.epub_smart_art_hint"]
    assert "25 hero" in hint_en and "35 Geographic" in hint_en

    hint_ru = i18n.TRANSLATIONS["ru_RU"]["set.epub_smart_art_hint"]
    assert "25 иллюстраций" in hint_ru and "35 пейзажей" in hint_ru


def test_full_rotation_image_size_under_100mb():
    """1340 章整池轮换，嵌入图片总体积应 < 100MB（可导入微信读书）。"""
    ch._CACHE.clear()
    hero = ch.available_heroes(ch.HERO_LIBRARY)
    tail = ch.available_heroes(ch.TAIL_LIBRARY)
    hp = ch.smart_hero_pool(SEED, hero)
    tp = ch.smart_tail_pool(SEED, tail)

    total = 0
    for lib, pool in ((ch.HERO_LIBRARY, hp), (ch.TAIL_LIBRARY, tp)):
        root = ch.hero_dir(lib)
        for a in pool:
            src = os.path.join(root, a["file"])
            if os.path.isfile(src):
                total += len(ch.make_faded_png(src, library=lib))
    assert total < 100 * 1024 * 1024, f"图片总体积 {total/1024/1024:.1f}MB 应 < 100MB"
