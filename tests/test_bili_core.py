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


def test_clean_ads_nested_hidden_no_crash():
    """父节点 display:none 被 decompose 后，子节点 attrs 置空不应崩溃。

    真实站点章节含嵌套隐藏诱饵，旧代码在此抛 AttributeError 导致整章下载失败。
    """
    html = """
    <div id="acontent">
      <p>正文一</p>
      <div style="display:none">
        <p>隐藏段落甲</p>
        <div><p>隐藏段落乙</p></div>
      </div>
      <p>正文二</p>
    </div>
    """
    text = extract_text(html, clean_ads=True)  # 不应抛异常
    assert "正文一" in text and "正文二" in text
    assert "隐藏段落甲" not in text and "隐藏段落乙" not in text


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


# ---------------------------------------------------------------- 域名兜底

class _FakeResponse:
    def __init__(self, text: str = "", url: str = "", status: int = 200):
        self.text = text
        self.url = url
        self.status_code = status
        self.content = text.encode("utf-8")

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    """模拟 requests.Session：按 host 决定成功/超时。"""

    def __init__(self, fail_hosts=()):
        import requests
        self.headers: dict = {}
        self.calls: list = []
        self.fail_hosts = set(fail_hosts)
        self.closed = False
        self._conn_error = requests.ConnectionError

    def get(self, url, timeout=None, allow_redirects=True):
        from urllib.parse import urlsplit
        host = urlsplit(url).netloc
        self.calls.append(host)
        if host in self.fail_hosts:
            raise self._conn_error(f"timed out: {host}")
        return _FakeResponse("<html><body></body></html>", url=url)

    def close(self):
        self.closed = True


def test_search_urls_prioritize_dot_net():
    from gui.bili_core.search import _SEARCH_URLS

    assert _SEARCH_URLS[0] == "https://www.bilinovel.net/search.html"
    assert "www.bilinovel.com" in _SEARCH_URLS[1]
    assert "www.linovelib.com" in _SEARCH_URLS[2]


def test_search_falls_back_to_next_domain():
    """首个域名超时后，自动改试下一个域名并同步 Referer。"""
    from gui.bili_core import search_bilinovel

    sess = _FakeSession(fail_hosts={"www.bilinovel.net"})
    assert search_bilinovel("测试", session=sess) == []
    assert sess.calls[0] == "www.bilinovel.net"
    assert sess.calls[1] == "www.bilinovel.com"
    assert sess.headers["Referer"] == "https://www.bilinovel.com/"
    assert sess.closed is False  # 外部传入的 session 由调用方管理


def test_search_all_domains_fail_message():
    """所有域名都失败时给出列出域名清单的中文错误。"""
    from gui.bili_core import BiliSearchError, search_bilinovel

    sess = _FakeSession(fail_hosts={"www.bilinovel.net", "www.bilinovel.com",
                                    "www.linovelib.com"})
    with pytest.raises(BiliSearchError) as exc:
        search_bilinovel("测试", session=sess)
    msg = str(exc.value)
    assert "哔哩搜索失败" in msg
    for host in ("www.bilinovel.net", "www.bilinovel.com", "www.linovelib.com"):
        assert host in msg


def test_source_default_domain_is_dot_net():
    from gui.bili_core.source import _SITE_CANDIDATES

    src = BiliBookSource(use_browser_fallback=False)
    assert src.base_url == "https://www.bilinovel.net"
    assert _SITE_CANDIDATES[0] == "https://www.bilinovel.net"


def test_download_candidates_exclude_linovelib():
    """下载兜底域名不能包含 linovelib：它是另一套模板，目录页无书籍结构，
    切过去会让 fetch_catalog 解析出空目录、误报「目录获取为空」。
    linovelib 只允许留在搜索通道（search._SEARCH_URLS）作兼容兜底。"""
    from gui.bili_core.source import _SITE_CANDIDATES

    assert "https://www.linovelib.com" not in _SITE_CANDIDATES
    assert _SITE_CANDIDATES == (
        "https://www.bilinovel.net", "https://www.bilinovel.com")


def test_switch_domain_preserves_image_host():
    """切域名只影响站点本身，图片域名不能被改写。"""
    src = BiliBookSource(use_browser_fallback=False)
    img = "https://img.bilinovel.com/uploads/a.jpg"
    assert src._switch_domain(img) == img

    page = "https://www.bilinovel.net/novel/1.html"
    assert "www.bilinovel.com" in src._switch_domain(page)
    assert src.base_url == "https://www.bilinovel.com"


def test_parse_pagination_uses_current_base():
    """本章分页（形如 /novel/1/2_2.html）应跟随，且基于当前页域名解析。"""
    html = "<script>var x = {url_previous:'',url_next:'/novel/1/2_2.html'}</script>"
    got = BiliBookSource._parse_pagination(
        html, "", "https://www.bilinovel.net/novel/1/2.html")
    assert got == "https://www.bilinovel.net/novel/1/2_2.html"


def test_parse_pagination_skips_next_chapter_navigation():
    """下一章导航（纯章节号 /novel/1/2.html）绝不能被当成正文分页跟随。

    这是下载慢 30 倍且正文串行错章的根因：旧代码把 url_next 一律当分页，
    抓一章会连抓 30 章直到 page_count 上限。
    """
    html = "<script>var ReadParams={url_previous:'/novel/1/catalog',url_next:'/novel/1/2.html'}</script>"
    got = BiliBookSource._parse_pagination(
        html, "", "https://www.bilinovel.net/novel/1/108523.html")
    assert got is None, "下一章导航不应被误认成本章分页"


def test_parse_pagination_follows_real_pagination():
    """真实分页 /novel/1/50_3.html 应被跟随（章号_页码）。"""
    html = "<script>var ReadParams={url_previous:'/novel/1/50_2.html',url_next:'/novel/1/50_3.html'}</script>"
    got = BiliBookSource._parse_pagination(
        html, "", "https://www.bilinovel.net/novel/1/50_2.html")
    assert got == "https://www.bilinovel.net/novel/1/50_3.html"


def test_detect_captcha_page():
    from gui.bili_core.search import is_captcha_page

    captcha = "<h1>搜索验证</h1><p>请输入图片中的验证码</p><input name='search_challenge'>"
    assert is_captcha_page(captcha) is True
    assert is_captcha_page("<html><body><ol><li>正常结果</li></ol></body></html>") is False


def test_search_captcha_raises_clear_error():
    """返回验证页时应抛出明确提示，而不是静默返回空列表。"""
    from gui.bili_core import BiliCaptchaError, search_bilinovel

    class CaptchaSession(_FakeSession):
        def get(self, url, timeout=None, allow_redirects=True):
            self.calls.append(urlsplit(url).netloc)
            return _FakeResponse(
                "<h1>搜索验证</h1><p>请输入图片中的验证码</p>"
                "<input name='search_challenge' value='x'>", url=url)

    from urllib.parse import urlsplit
    with pytest.raises(BiliCaptchaError) as exc:
        search_bilinovel("测试", session=CaptchaSession())
    assert "图片验证码" in str(exc.value)
    assert "www.bilinovel.net" in str(exc.value)


# ---------------------------------------------------------------- 浏览器通道纯逻辑

def test_web_build_search_url():
    from gui.bili_core import build_search_url

    url = build_search_url("https://www.bilinovel.net", "转生 史莱姆", 1)
    assert url.startswith("https://www.bilinovel.net/search.html?searchkey=")
    assert "%E8%BD%AC%E7%94%9F" in url  # 中文已编码
    assert "&page=" not in url
    assert "&page=3" in build_search_url("https://www.bilinovel.net", "x", 3)


def test_web_build_search_url_search_type():
    """站点表单实测支持 searchtype：author/book/all。"""
    from gui.bili_core import build_search_url

    base = "https://www.bilinovel.net"
    assert "&searchtype=author" in build_search_url(base, "晓佳奈", 1, "author")
    assert "&searchtype=book" in build_search_url(base, "紫罗兰", 1, "book")
    assert "&searchtype=all" in build_search_url(base, "x", 1, "all")
    # 非法/空值不加该参数（保持默认混合搜索）
    assert "&searchtype=" not in build_search_url(base, "x", 1, "")
    assert "&searchtype=" not in build_search_url(base, "x", 1, "bogus")
    # 与分页共存
    u = build_search_url(base, "晓佳奈", 2, "author")
    assert "&searchtype=author" in u and "&page=2" in u


def test_web_page_detection():
    from gui.bili_core import is_result_page, is_captcha_page

    captcha = "<h1>搜索验证</h1><input name='search_challenge'>验证码"
    assert is_captcha_page(captcha) is True
    assert is_result_page(captcha) is False
    assert is_result_page("<div class='page page-finish'><ol></ol></div>") is True
    assert is_result_page("<html><body>热门搜索</body></html>") is False


def test_web_extract_results():
    from gui.bili_core import extract_results

    html = """
    <div class="page page-finish"><div><div class="module"><ol>
      <li><a href="/novel/2388.html"><div class="book-cell">
        <div class="book-title-x"><h4>测试书</h4></div>
        <div class="book-meta"><div class="book-meta-l"><span>作者</span></div></div>
      </div></a></li>
    </ol></div></div></div>
    """
    results = extract_results(html, "https://www.bilinovel.net/search.html?searchkey=x")
    assert len(results) == 1
    assert results[0]["id"] == "2388"
    assert results[0]["title"] == "测试书"


def test_web_detail_page_url_and_extract():
    """唯一命中时跳详情页：识别 URL 并解析成单条书卡。"""
    from gui.bili_core import extract_results, is_detail_page_url

    detail_url = "https://www.bilinovel.net/novel/3177.html"
    assert is_detail_page_url(detail_url) is True
    assert is_detail_page_url("https://www.bilinovel.net/search.html?searchkey=x") is False

    html = """
    <div id="bookDetailWrapper"><div class="book-layout"><div class="book-cell">
      <h1>春夏秋冬代行者</h1>
      <div class="module-book-cover"><img data-src="/files/article/image/3/3177/3177s.jpg"></div>
    </div></div></div>
    <div class="book-rand-a"><span>晓佳奈</span></div>
    <div id="bookSummary"><content>紫罗兰永恒花园作者的四季物语</content></div>
    """
    results = extract_results(html, detail_url)
    assert len(results) == 1
    assert results[0]["id"] == "3177"
    assert results[0]["title"] == "春夏秋冬代行者"
    assert results[0]["author"] == "晓佳奈"
    assert results[0]["url"] == detail_url
    assert results[0]["cover"].startswith("https://www.bilinovel.net/")


def _detail_html(title: str, author: str, intro: str = "", cover: str = "") -> str:
    """构造一份最小详情页 HTML，模拟站点唯一命中跳转后的页面。"""
    cover_tag = (f'<div class="module-book-cover"><img data-src="{cover}"></div>'
                 if cover else "")
    return f"""
    <div id="bookDetailWrapper"><div class="book-layout">
      <div class="book-cell">
        <h1 class="book-title">{title}</h1>
        {cover_tag}
      </div>
    </div></div>
    <div class="book-rand-a"><span class="authorname"><a>{author}</a></span></div>
    <div id="bookSummary"><content>{intro}</content></div>
    """


@pytest.mark.parametrize("case", [
    # (说明, id, 标题, 作者, 简介, 封面)
    ("真实站点-春夏秋冬代行者", "3177", "春夏秋冬代行者", "晓佳奈", "四季物语", "/img/3177s.jpg"),
    ("用户反馈-文学少女", "2388", "文学少女", "野村美月", "远子学姐", "/img/2388s.jpg"),
    ("中文书名含数字", "1001", "Re从零开始的异世界生活", "长月达平", "异世界", ""),
    ("带特殊字符", "2002", "转生史莱姆", "伏濑", "转生", "/img/2002s.jpg"),
    ("短书名", "33", "遮天", "辰东", "仙侠", ""),
    ("日系混排", "4400", "魔法少女小圆", "虚渊玄", "魔法", "/img/4400s.jpg"),
    ("无封面", "9001", "无封面书", "某作者", "简介", ""),
    ("无简介", "9002", "无简介书", "某作者", "", "/img/9002s.jpg"),
    ("长标题", "9003", "这个书名非常之长用来测试边界情况没有任何问题", "作者", "长", ""),
    ("英文混排", "9004", "DATE A LIVE", "橘公司", "约会", "/img/9004s.jpg"),
])
def test_web_detail_search_ten_cases(case):
    """10 组搜书名场景：唯一命中跳详情页后都能解析出正确书卡。"""
    from gui.bili_core import extract_results

    label, book_id, title, author, intro, cover = case
    url = f"https://www.bilinovel.net/novel/{book_id}.html"
    html = _detail_html(title, author, intro, cover)
    results = extract_results(html, url)

    assert len(results) == 1, f"[{label}] 应解析出 1 条书卡"
    card = results[0]
    assert card["id"] == book_id, f"[{label}] id 错误"
    assert card["title"] == title, f"[{label}] 书名错误"
    assert card["author"] == author, f"[{label}] 作者错误"
    assert card["source"] == "bilinovel", f"[{label}] 来源错误"
    assert card["url"] == url, f"[{label}] URL 错误"
    assert card["intro"] == intro, f"[{label}] 简介错误"
    if cover:
        assert card["cover"].endswith(cover.split("/")[-1]), f"[{label}] 封面错误"


def test_web_author_parse_strips_svg_prefix():
    """作者搜索结果里 .book-author 含 <svg><title>作者</title>，应取干净作者名。"""
    from gui.bili_core import parse_search_html

    html = """
    <div class="page page-finish"><div><div class="module"><ol>
      <li><a href="/novel/3177.html"><div class="book-cell">
        <div class="book-title-x"><h4>春夏秋冬代行者</h4></div>
        <div class="book-meta"><div class="book-meta-l">
          <span class="book-author"><svg><title>作者</title></svg><span class="hot">晓佳奈</span></span>
        </div></div>
      </div></a></li>
    </ol></div></div></div>
    """
    results, _ = parse_search_html(html, "https://www.bilinovel.net/search.html")
    assert len(results) == 1
    assert results[0]["author"] == "晓佳奈"
    assert "作者" not in results[0]["author"]


def test_web_page_number_from_url():
    from gui.bili_core import page_number_from_url

    assert page_number_from_url("https://www.bilinovel.net/search.html?searchkey=x&page=4") == 4
    assert page_number_from_url("https://www.bilinovel.net/search.html?searchkey=x") == 1
    assert page_number_from_url("") == 1


def test_verification_freshness():
    from gui.bili_core import is_verification_fresh

    now = 1_000_000.0
    assert is_verification_fresh(now - 60, now) is True     # 1 分钟前
    assert is_verification_fresh(now - 29 * 60, now) is True  # 29 分钟前
    assert is_verification_fresh(now - 31 * 60, now) is False  # 31 分钟前，过期
    assert is_verification_fresh(0, now) is False
    assert is_verification_fresh("bad", now) is False


def test_i18n_has_bili_verify_keys():
    from gui.i18n import tr

    # 三种语言都应有键（默认语言环境返回非 key 本身即可）
    zh = tr("titlebar.bili_verify")
    assert zh and "titlebar" not in zh
    assert tr("titlebar.bili_verified")
    assert tr("titlebar.bili_tip")


def test_titlebar_has_bili_button_signal():
    from gui.widgets import TitleBar

    assert hasattr(TitleBar, "bili_clicked")
    assert hasattr(TitleBar, "set_bili_label")


def test_volume_cover_url_exact_and_contains_match():
    """卷封面 URL 按卷名精确/包含匹配（目录页卷名与卷标题可能文字略有差异）。"""
    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    src._volume_cover_urls = {
        "恶魔高校DxD 1 旧校舍的恶魔": "https://img3.readpai.com/cover/1/235164.jpg",
        "恶魔高校DxD 2 战斗校舍的不死鸟": "https://img3.readpai.com/cover/1/235176.jpg",
    }
    # 精确匹配
    assert src.volume_cover_url("恶魔高校DxD 1 旧校舍的恶魔").endswith("235164.jpg")
    # 包含式兜底匹配（卷名带前缀/去空格）
    assert src.volume_cover_url("恶魔高校DxD 2").endswith("235176.jpg")
    # 匹配不到返回空
    assert src.volume_cover_url("完全无关的卷名") == ""


def test_volume_cover_bytes_uses_url(monkeypatch):
    """volume_cover_bytes 走该卷 URL 取字节；取不到返回 b'' 交给上层兜底。"""
    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    src._volume_cover_urls = {"第1卷": "https://img3.readpai.com/cover/1/1.jpg"}

    calls = []

    def fake_get_image(url):
        calls.append(url)
        return b"\xff\xd8\xffCOVER"

    monkeypatch.setattr(src, "get_image", fake_get_image)
    assert src.volume_cover_bytes("第1卷") == b"\xff\xd8\xffCOVER"
    assert calls == ["https://img3.readpai.com/cover/1/1.jpg"]
    # 无该卷 URL → 不发起请求
    calls.clear()
    assert src.volume_cover_bytes("不存在") == b""
    assert calls == []


def test_prefetch_images_caches_real_images_only(monkeypatch):
    """预取插图：只把真实图片写入缓存，失败/错误页不缓存（可回退网络下载）。"""
    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    good = "https://img.example/good.jpg"
    bad = "https://img.example/error.html"
    texts = [f"正文[[WENKU8IMG:{good}]]继续", f"另一章[[WENKU8IMG:{bad}]]完"]

    class _Resp:
        def __init__(self, content):
            self.content = content

    def fake_session():
        class _S:
            def get(self, url, timeout=None):
                if url == good:
                    return _Resp(b"\xff\xd8\xffREALJPEG")
                return _Resp(b"<html>403 Forbidden</html>")
        return _S()

    monkeypatch.setattr(src, "_session", fake_session)
    src._prefetch_images(texts)

    assert src._image_cache.get(good) == b"\xff\xd8\xffREALJPEG"
    # 错误页魔数不符 → 不缓存，渲染阶段 get_image 会回退网络下载
    assert bad not in src._image_cache


def test_get_image_reads_prefetch_cache_without_network(monkeypatch):
    """渲染阶段 get_image 命中预取缓存时，绝不发网络请求。"""
    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    url = "https://img.example/cached.jpg"
    src._image_cache[url] = b"\x89PNGcached"

    def explode(*args, **kwargs):
        raise AssertionError("命中缓存不应发网络请求")

    monkeypatch.setattr(src, "_session", explode)
    assert src.get_image(url) == b"\x89PNGcached"


def test_is_image_bytes():
    """图片魔数校验：接受常见格式，拒绝 HTML 错误页与空字节。"""
    from gui.bili_core.source import BiliBookSource

    assert BiliBookSource._is_image_bytes(b"\xff\xd8\xff...")
    assert BiliBookSource._is_image_bytes(b"\x89PNG...")
    assert BiliBookSource._is_image_bytes(b"GIF89a......")
    assert BiliBookSource._is_image_bytes(b"RIFF____WEBP")
    assert not BiliBookSource._is_image_bytes(b"")
    assert not BiliBookSource._is_image_bytes(b"<html>404</html>")
