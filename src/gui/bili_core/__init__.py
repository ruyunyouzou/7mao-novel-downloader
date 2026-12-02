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
    extract_text, clean_ad_nodes, strip_site_error,
)
from .source import BiliBookSource, BiliError
from .search import (
    BiliCaptchaError, BiliSearchError, is_captcha_page,
    parse_search_html, search_bilinovel, clean_cjk_spacing,
)
from .web_search import (
    build_search_url, is_result_page, is_search_page, extract_results,
    next_page_url, page_number_from_url, is_verification_fresh,
    is_detail_page_url, extract_detail_result, throttle_wait_ms,
)

__all__ = [
    "ChapterLogError", "ChapterLogTemplate", "ShuffleParams",
    "parse_template", "get_shuffle_params", "extract_chapter_id",
    "build_restore_indices", "restore_content", "restore_html",
    "extract_text", "clean_ad_nodes", "strip_site_error",
    "BiliBookSource", "BiliError",
    "BiliSearchError", "BiliCaptchaError", "is_captcha_page",
    "parse_search_html", "search_bilinovel", "clean_cjk_spacing",
    "build_search_url", "is_result_page", "is_search_page", "extract_results",
    "next_page_url", "page_number_from_url", "is_verification_fresh",
    "is_detail_page_url", "extract_detail_result", "throttle_wait_ms",
]
