# -*- coding: utf-8 -*-
"""哔哩搜索结果标题「关键词边界被插空格」回归测试。

站点把**命中的整个关键词**用 <em>/<b>/<span> 高亮标签包起来，且标签两侧
常带空格。BeautifulSoup 的 get_text(" ", strip=True) 又会在每个高亮片段
边界再插一个空格，于是书名「Re:从零开始的异世界生活」被显示成
「Re: 从零开始 的异世界生活」——关键词「从零开始」整体没散，但它和后面的
「的异世界生活」之间多出一道空格。修复后用无分隔符拼接 + 清理 CJK 间空格。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))


def test_clean_cjk_spacing_removes_keyword_boundary_gap():
    """核心场景：关键词整体后紧跟「的…」，中间的空格应清掉。"""
    from gui.bili_core.search import clean_cjk_spacing

    assert clean_cjk_spacing("从零开始 的异世界生活") == "从零开始的异世界生活"
    assert clean_cjk_spacing("Re: 从零开始 的异世界生活") == "Re: 从零开始的异世界生活"
    assert clean_cjk_spacing("从零开始 的魔法书") == "从零开始的魔法书"


def test_clean_cjk_spacing_keeps_ascii_spaces():
    """中英/中数之间的空格应保留，不能误删。"""
    from gui.bili_core.search import clean_cjk_spacing

    assert clean_cjk_spacing("Re: Zero 起始 2 章") == "Re: Zero 起始 2 章"
    assert clean_cjk_spacing("Overlord 不死者 之王") == "Overlord 不死者之王"


def test_clean_cjk_spacing_handles_japanese_kana():
    """日文假名边界的空格同样清理。"""
    from gui.bili_core.search import clean_cjk_spacing

    assert clean_cjk_spacing("ゼロから 始める异世界") == "ゼロから始める异世界"


def test_parse_search_html_title_with_highlight_tags():
    """真实结构：整个关键词被 <em> 包住且两侧带空格，解析后标题不应有边界空格。"""
    from gui.bili_core.search import parse_search_html

    html = """
    <body><div class="page page-finish"><div><div class="module"><ol>
      <li><a href="/novel/123.html">
        <div class="book-cell">
          <div class="book-cover"><img src="//img.example/1.jpg"></div>
          <div class="book-title-x"><h4>Re: <em>从零开始</em> 的异世界生活 短篇集</h4></div>
          <div class="book-meta"><div class="book-meta-l"><span>长月达平</span></div></div>
          <p>简介</p>
        </div>
      </a></li>
      <li><a href="/novel/456.html">
        <div class="book-cell">
          <div class="book-title-x"><h4><span>从零开始</span> 的魔法书</h4></div>
        </div>
      </a></li>
    </ol></div></div></div></body>
    """
    results, _ = parse_search_html(html, "https://www.bilinovel.net")
    assert len(results) == 2

    title1 = results[0]["title"]
    assert "从零开始 的异世界生活" not in title1, f"关键词边界不应有空格：{title1}"
    assert "从零开始的异世界生活" in title1
    assert title1 == "Re: 从零开始的异世界生活短篇集"

    title2 = results[1]["title"]
    assert title2 == "从零开始的魔法书"
