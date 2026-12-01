# -*- coding: utf-8 -*-
"""混淆字体映射（移植自 bestnite 使用的 font-mapper 思路）。

哔哩轻小说部分章节最后一个 <p> 使用 ``font-family: "read"`` 的自定义字体，
字符码位被替换成随机私用区码位。 bestnite 通过比对 read.ttf 与 MI LANTING.ttf
的字形轮廓（GlyphOutline）建立「混淆码位 -> 正确字符」映射。

本模块用 fontTools 实现同样的轮廓哈希匹配：对每个字形计算标准化轮廓签名，
在目标字体里找签名相同的字形，取其 Unicode 码位。初始化一次后缓存映射表。
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Dict, Optional

_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_OBFUSCATED_FONT = os.path.join(_FONT_DIR, "read.ttf")
_TARGET_FONT = os.path.join(_FONT_DIR, "MI LANTING.ttf")


def _glyph_signature(font, glyph_name: str) -> Optional[tuple]:
    """计算字形的轮廓签名（坐标 + 轮廓数量），忽略缩放/位置差异。"""
    try:
        glyph_set = font.getGlyphSet()
        if glyph_name not in glyph_set:
            return None
        glyph = glyph_set[glyph_name]
        from fontTools.pens.recordingPen import RecordingPen
        pen = RecordingPen()
        glyph.draw(pen)
        if not pen.value:
            return None
        # 把操作与坐标转成可哈希的元组
        sig = []
        for op, args in pen.value:
            sig.append((op, tuple(
                tuple(round(v, 2) for v in a) if isinstance(a, (list, tuple))
                else (round(a, 2) if isinstance(a, (int, float)) else a)
                for a in args
            )))
        return tuple(sig)
    except Exception:  # noqa: BLE001
        return None


@lru_cache(maxsize=1)
def build_mapping() -> Dict[int, str]:
    """构建 混淆码位 -> 正确字符 的映射表。失败返回空字典。"""
    try:
        from fontTools.ttLib import TTFont
    except ImportError:
        return {}
    if not (os.path.isfile(_OBFUSCATED_FONT) and os.path.isfile(_TARGET_FONT)):
        return {}

    try:
        obf_font = TTFont(_OBFUSCATED_FONT)
        target_font = TTFont(_TARGET_FONT)
    except Exception:  # noqa: BLE001
        return {}

    # 目标字体：轮廓签名 -> 字符
    try:
        target_cmap = target_font.getBestCmap() or {}
        target_sigs: Dict[tuple, str] = {}
        for codepoint, gname in target_cmap.items():
            sig = _glyph_signature(target_font, gname)
            if sig is not None and sig not in target_sigs:
                target_sigs[sig] = chr(codepoint)
    except Exception:  # noqa: BLE001
        return {}

    mapping: Dict[int, str] = {}
    try:
        obf_cmap = obf_font.getBestCmap() or {}
        for codepoint, gname in obf_cmap.items():
            sig = _glyph_signature(obf_font, gname)
            if sig is not None and sig in target_sigs:
                mapping[codepoint] = target_sigs[sig]
    except Exception:  # noqa: BLE001
        return {}
    return mapping


def map_text(text: str) -> str:
    """把混淆文本映射回正常字符。"""
    mapping = build_mapping()
    if not mapping:
        return text
    return "".join(mapping.get(ord(ch), ch) for ch in text)


def is_available() -> bool:
    """字体映射是否可用。"""
    return bool(build_mapping())
