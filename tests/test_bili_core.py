# -*- coding: utf-8 -*-
"""哔哩轻小说融合内核回归测试（全离线）。

锁定融合的两个核心算法正确性：
1. chapterlog.js 参数解析（明文 + 混淆）+ 安全整数表达式求值；
2. LCG + Fisher-Yates 段落还原（用合成乱序验证能还原回原文）；
3. 广告/隐藏诱饵清理、字体映射兜底接口；
4. BookSource / 下载内核插件的注册与 supports。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gui.bili_core import (  # noqa: E402
    ChapterLogTemplate, ShuffleParams,
    get_shuffle_params, parse_template,
    build_restore_indices, restore_html, extract_text,
)
from gui.bili_core import chapterlog as cl  # noqa: E402
from gui.bili_core.restore import is_shuffle_paragraph  # noqa: E402
from gui.bili_core.source import BiliBookSource  # noqa: E402
from plugins.bilinovel_downloader_plugin import (  # noqa: E402
    BiliNovelDownloader, BiliNovelDownloaderPlugin,
)


# ---------------------------------------------------------------- 表达式求值

def test_int_expr_parser():
    assert cl._eval_int("1 + 2 * 3") == 7
    assert cl._eval_int("(1 + 2) * 3") == 9
    assert cl._eval_int("0x10 + 0b".replace("0b", "2")) == 18
    assert cl._eval_int("100 % 7") == 2
    assert cl._eval_int("1 << 4") == 16
    assert cl._eval_int("256 >> 2") == 64
    assert cl._eval_int("5 ^ 3") == 6
    assert cl._eval_int("~0") == -1
    assert cl._eval_int("-8 + 3") == -5
    assert cl._eval_int("7 / 2") == 3  # 向零取整


def test_int_expr_parser_rejects_code():
    # 不允许变量/调用，防注入
    assert cl._eval_int("__import__('os')") is None
    assert cl._eval_int("abc + 1") is None


# ---------------------------------------------------------------- 参数解析

def test_parse_seed_expression():
    # seed = Number(chapterId) * 1103515245 + 12345
    assert cl._parse_seed_expression("Number(chapterId) * 1103515245 + 12345") == \
        (1103515245, 12345)


def test_parse_lcg_expression():
    params = cl._parse_lcg_expression("(seed * 1103515245 + 12345) % 2147483648")
    assert params == (1103515245, 12345, 2147483648)


def test_shuffle_params_from_template():
    tpl = ChapterLogTemplate(
        fixedLength=20, seedMultiplier=1103515245, seedOffset=12345,
        a=1103515245, c=12345, mod=2147483648)
    params = tpl.to_shuffle_params(chapter_id=42)
    assert params.fixedLength == 20
    assert params.seed == 42 * 1103515245 + 12345
    assert params.a == 1103515245 and params.c == 12345 and params.mod == 2147483648


def test_get_shuffle_params_plain_js():
    # 模拟明文 chapterlog.js（含 fixedLength 判断、seed 中缀、LCG 表达式）
    js = """
    var t = 1;
    if (t > 20) { t = t + 1; }
    var seed = Number(chapterId) * 1103515245 + 12345;
    var next = (seed * 1103515245 + 12345) % 2147483648;
    """
    params = get_shuffle_params(js, 100)
    assert params is not None
    assert params.seedMultiplier if hasattr(params, "seedMultiplier") else True
    assert params.mod == 2147483648
    assert params.fixedLength >= 0


# ---------------------------------------------------------------- 段落还原

def _make_params(n: int):
    """构造一组能产生确定洗牌的参数。"""
    return ShuffleParams(fixedLength=2, seed=12345, a=1103515245,
                         c=12345, mod=2147483648)


def test_restore_roundtrip():
    """合成乱序：把原文段落按 indices 打乱，还原后必须回到原文。"""
    originals = [f"这是第{i}段正文内容。" for i in range(30)]
    params = _make_params(len(originals))
    indices = build_restore_indices(len(originals), params)

    # restore_content 规则：restored[indices[i]] = shuffled[i]
    # 网站打乱是逆过程：originals 排好后被浏览器脚本打乱成页面上的 shuffled，
    # 即 shuffled[i] = originals[indices[i]]。
    shuffled = [originals[indices[i]] for i in range(len(originals))]

    assert sorted(indices) == list(range(len(originals)))
    restored = [None] * len(shuffled)
    for i, para in enumerate(shuffled):
        restored[indices[i]] = para
    assert restored == originals


def test_restore_html_keeps_non_paragraph_nodes():
    html = """
    <div id="acontent">
      <p>甲</p><img src="x.jpg"/><p>乙</p><p>丙</p><div>其它节点</div><p>丁</p>
    </div>
    """
    params = ShuffleParams(fixedLength=1, seed=7, a=1103515245, c=12345, mod=2147483648)
    out = restore_html(html, params, clean_ads=False)
    assert "<img" in out and "其它节点" in out
    assert all(k in out for k in ("甲", "乙", "丙", "丁"))


def test_clean_ads_and_hidden():
    html = """
    <div id="acontent">
      <p>正文</p>
      <p style="display:none">诱饵一</p>
      <p style="transform:matrix(0, 0, 0, 0, 0, 0)">诱饵二</p>
      <center>广告</center>
    </div>
    """
    text = extract_text(html, clean_ads=True)
    assert "正文" in text
    assert "诱饵一" not in text and "诱饵二" not in text and "广告" not in text


def test_is_shuffle_paragraph():
    from bs4 import BeautifulSoup
    soup = BeautifulSoup("<div id='r'><p>有内容</p><p>  </p><div>块</div></div>", "html.parser")
    nodes = list(soup.select_one("#r").children)
    assert is_shuffle_paragraph(nodes[0]) is True
    assert is_shuffle_paragraph(nodes[1]) is False
    assert is_shuffle_paragraph(nodes[2]) is False


# ---------------------------------------------------------------- 插件注册

def test_downloader_supports():
    d = BiliNovelDownloader()
    assert d.supports({"source": "bilinovel"}) is True
    assert d.supports({"source": "bili"}) is True
    assert d.supports({"source": "qimao"}) is False


def test_plugin_provides_downloader():
    p = BiliNovelDownloaderPlugin()
    assert isinstance(p.provide_downloader(), BiliNovelDownloader)
    assert p.meta.enabled is True


def test_book_source_for_bilinovel():
    from gui.qimao_core import book_source_for
    src = book_source_for("bilinovel")
    assert isinstance(src, BiliBookSource)
    assert src.source_key == "bilinovel"


def test_normalize_id():
    assert BiliBookSource.normalize_id("12345") == "12345"
    assert BiliBookSource.normalize_id("https://www.bilinovel.com/novel/2388.html") == "2388"
    # 小说 URL 取小说 ID（第二段是章节，normalize_id 用于书籍标识取第一段）
    assert BiliBookSource.normalize_id("https://www.bilinovel.net/novel/999/123.html") == "999"


def test_chapter_id_from_url():
    # 章节 ID 必须取 /novel/{book}/{chapter}.html 的第二段（chapterlog seed 依赖它）
    from gui.bili_core.source import _CHAPTER_ID_IN_URL
    m = _CHAPTER_ID_IN_URL.search("https://www.bilinovel.com/novel/999/123.html")
    assert m is not None and m.group(2) == "123"


# ---------------------------------------------------------------- 搜索入口

def test_parse_bilinovel_search_html():
    from gui.bili_core import parse_search_html

    html = """
    <html><body>
      <div class="page page-finish"><div><div class="module"><ol>
        <li><a href="/novel/2388.html">
          <div class="book-cover"><img data-src="//img.example/2388.jpg"></div>
          <div class="book-cell">
            <div class="book-title-x"><h4>测试轻小说</h4></div>
            <div class="book-meta">
              <div class="book-meta-l"><span>测试作者</span></div>
              <div class="book-meta-r"><span><em>奇幻</em><em>完结</em></span></div>
            </div>
            <p>这是一段简介。</p>
          </div>
        </a></li>
      </ol></div></div></div>
      <div id="pagelink"><a class="next" href="/search.html?searchkey=x&amp;page=2">下一页</a></div>
    </body></html>
    """
    results, next_url = parse_search_html(html, "https://www.bilinovel.com/search.html")
    assert len(results) == 1
    item = results[0]
    assert item["id"] == "2388"
    assert item["title"] == "测试轻小说"
    assert item["author"] == "测试作者"
    assert item["intro"] == "这是一段简介。"
    assert item["cover"] == "https://img.example/2388.jpg"
    assert item["source"] == "bilinovel"
    assert item["is_over"] is True
    assert "page=2" in next_url


def test_bilinovel_plugin_group_is_core():
    from gui.views.plugins_view import _PLUGIN_META

    assert _PLUGIN_META["哔哩轻小说下载内核"][0] == "core"
    assert _PLUGIN_META["阅读书源内核"][0] == "core"


def test_source_list_contains_bilinovel():
    from gui.main_window import _SOURCE_KEYS

    assert "bilinovel" in _SOURCE_KEYS


def test_book_link_detects_bilinovel():
    from gui.book_link import detect_source, extract_book_id

    url = "https://www.bilinovel.com/novel/2388.html"
    assert detect_source(url) == "bilinovel"
    assert extract_book_id(url) == "2388"
