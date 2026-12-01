# -*- coding: utf-8 -*-
"""哔哩轻小说内核（融合 bili_novel_packer 算法 + bestnite 浏览器兜底）。

- chapterlog：chapterlog.js 洗牌参数解析 + 安全整数表达式求值
- restore：LCG + Fisher-Yates 段落还原 + 广告/隐藏诱饵清理
- fontmap：混淆字体（read.ttf）到正常字体的字形轮廓映射
- browser：Playwright 浏览器兜底（可选）
- source：BiliBookSource，接入宿主 build_txt 导出体系
"""

from .chapterlog import (
    ChapterLogError, ChapterLogTemplate, ShuffleParams,
    parse_template, get_shuffle_params, extract_chapter_id,
)
from .restore import (
    build_restore_indices, restore_content, restore_html,
    extract_text, clean_ad_nodes,
)
from .source import BiliBookSource, BiliError
from .search import parse_search_html, search_bilinovel

__all__ = [
    "ChapterLogError", "ChapterLogTemplate", "ShuffleParams",
    "parse_template", "get_shuffle_params", "extract_chapter_id",
    "build_restore_indices", "restore_content", "restore_html",
    "extract_text", "clean_ad_nodes",
    "BiliBookSource", "BiliError",
    "parse_search_html", "search_bilinovel",
]
