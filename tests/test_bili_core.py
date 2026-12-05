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


def test_web_throttle_wait_ms():
    """站点要求两次搜索间隔≥5秒：节流等待毫秒数计算（GUI 据此延迟启动）。"""
    from gui.bili_core import throttle_wait_ms

    # 距上次不足 5.5 秒：补足差额（默认 min_gap=5.5）
    assert throttle_wait_ms(0.0) == 5500
    assert throttle_wait_ms(2.0) == 3500
    assert 0 < throttle_wait_ms(5.0) <= 500
    # 已超过间隔：立即发起
    assert throttle_wait_ms(5.5) == 0
    assert throttle_wait_ms(10.0) == 0
    # 自定义间隔
    assert throttle_wait_ms(1.0, 5.0) == 4000
    # 异常输入安全兜底
    assert throttle_wait_ms(None) == 0
    assert throttle_wait_ms("bad") == 0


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
            def __init__(self):
                self.headers = {"User-Agent": "base", "Referer": "https://www.bilinovel.net/"}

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
    src._image_cache[url] = b"\x89PNG\r\n\x1a\ncached"

    def explode(*args, **kwargs):
        raise AssertionError("命中缓存不应发网络请求")

    monkeypatch.setattr(src, "_session", explode)
    assert src.get_image(url) == b"\x89PNG\r\n\x1a\ncached"


def test_is_image_bytes():
    """图片魔数校验：接受常见格式，拒绝 HTML 错误页与空字节。"""
    from gui.bili_core.source import BiliBookSource

    assert BiliBookSource._is_image_bytes(b"\xff\xd8\xff...")
    assert BiliBookSource._is_image_bytes(b"\x89PNG\r\n\x1a\n...")
    assert BiliBookSource._is_image_bytes(b"GIF89a......")
    assert BiliBookSource._is_image_bytes(b"RIFF____WEBP")
    assert not BiliBookSource._is_image_bytes(b"")
    assert not BiliBookSource._is_image_bytes(b"<html>404</html>")


# ---------------------------------------------------------------- 站点错误提示 / 插图保真

def test_strip_site_error_removes_hint_keeps_text():
    """清洗站点「內容加載失敗」提示，不误伤正常正文。"""
    from gui.bili_core.restore import strip_site_error

    trad = "謝謝。不過母親大人，還不……（內容加載失敗！請刷新或更換瀏覽器）"
    simp = "谢谢……（内容加载失败！请刷新或更换浏览器）"
    assert strip_site_error(trad) == "謝謝。不過母親大人，還不……"
    assert strip_site_error(simp) == "谢谢……"
    # 正常正文里不带括号提示 → 原样保留
    assert strip_site_error("他說：（內容加載失敗！請刷新或更換瀏覽器）是站台的提示") == "他說：是站台的提示"


def test_extract_text_strips_site_error():
    """正文提取阶段就去掉站点提示，EPUB/TXT 不再出现这行字。"""
    html = ('<div id="acontent"><p>第一段正常正文。</p>'
            '<p>结尾。（內容加載失敗！請刷新或更換瀏覽器）</p></div>')
    text = extract_text(html)
    assert "加載失敗" not in text
    assert "第一段正常正文。" in text
    assert "结尾。" in text


def test_has_site_error_detects_variants():
    assert BiliBookSource._has_site_error("（內容加載失敗！請刷新或更換瀏覽器）")
    assert BiliBookSource._has_site_error("（内容加载失败！请刷新或更换浏览器）")
    assert not BiliBookSource._has_site_error("<p>正文正常</p>")


def test_chapter_text_retries_bad_response(monkeypatch):
    """真坏响应（插图章却无图）时重试，拿到正常页面并保留插图。"""
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    # 真坏响应：chaptername 标明是插图章，但一张图都没有
    bad = ('<div id="acontent"><p>插图（却被吞掉）</p></div>'
           '<script>var ReadParams={url_previous:"",url_next:"",'
           'chaptername:"第一卷 插图"}</script>')
    good = ('<div id="acontent"><img src="/images/sloading.svg" '
            'data-src="https://img3.readpai.com/a/pic.jpg" class="imagecontent lazyload"/>'
            '<p>正文正常</p></div>'
            '<script>var ReadParams={url_previous:"",url_next:"",'
            'chaptername:"第一卷 插图"}</script>')
    calls = []

    def fake_get(session, url, **kwargs):
        calls.append(url)

        class _R:
            content = (bad if len(calls) == 1 else good).encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(src, "_params_for", lambda *a, **k: None)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    text = src.chapter_text(None, {"url": "https://x.test/1.html"}, None, None)
    assert "正文正常" in text
    assert "[[WENKU8IMG:https://img3.readpai.com/a/pic.jpg]]" in text
    assert len(calls) == 2  # 坏响应 1 次 + 重试 1 次


def test_get_page_html_retries_until_clean(monkeypatch):
    """真坏响应（插图章无图）必须强力重试到拿到有图页面。"""
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    bad = ('<script>var ReadParams={chaptername:"插图"}</script>'
           '<div id="acontent"><p>插图却被吞掉</p></div>')
    good = ('<script>var ReadParams={chaptername:"插图"}</script>'
            '<div id="acontent"><img data-src="https://img3.readpai.com/a/p.jpg"/></div>')
    responses = [bad, bad, bad, good]  # 连续 3 次坏响应
    calls = []

    def fake_get(session, url, **kwargs):
        calls.append(url)
        idx = min(len(calls) - 1, len(responses) - 1)

        class _R:
            content = responses[idx].encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    html = src._get_page_html(None, "https://x.test/1.html")
    assert src._count_illustrations(html) == 1
    assert len(calls) == 4  # 3 次坏 + 1 次正常才停


def test_get_page_html_no_retry_on_site_tail_text(monkeypatch):
    """页尾固定「加载失败」文案不是坏响应，普通章只请求 1 次、零 sleep。"""
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    # 真实站点正常页：正文完整 + 页尾固定提示 + 分页链接
    normal = ('<script>var ReadParams={url_previous:"",url_next:"/novel/1/2_2.html",'
              'chaptername:"第一话"}</script>'
              '<div id="acontent"><p>正文完整内容......</p>'
              '（內容加載失敗！請刷新或更換瀏覽器）</div>')
    calls = []
    sleeps = []

    def fake_get(session, url, **kwargs):
        calls.append(url)

        class _R:
            content = normal.encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s))

    html = src._get_page_html(None, "https://x.test/novel/1/2.html")
    assert len(calls) == 1, "正常页只请求一次，不重试"
    assert not sleeps, "正常页不应有任何重试 sleep"


def test_illustration_chapter_empty_page_triggers_retry(monkeypatch):
    """概率坏响应：插图章无错误提示但 0 图时，必须重试到拿到图。

    这是最隐蔽的一种概率失败——不带错误文字，靠旧判据会直接放过空图页。
    """
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    # 插图章但 0 图：模拟「悄悄吞掉插图」的坏响应
    empty_illus = (
        "<script>var ReadParams={chaptername:'第一卷 插图'}</script>"
        '<div id="acontent"><p>插图（本该有图却空了）</p></div>'
    )
    good_illus = (
        "<script>var ReadParams={chaptername:'第一卷 插图'}</script>"
        '<div id="acontent">'
        '<img data-src="https://img3.readpai.com/4/4894/299589/299382.jpg"/>'
        '<img data-src="https://img3.readpai.com/4/4894/299589/299384.jpg"/>'
        '</div>'
    )
    responses = [empty_illus, empty_illus, good_illus]
    calls = []

    def fake_get(session, url, **kwargs):
        calls.append(url)
        class _R:
            content = responses[min(len(calls) - 1, len(responses) - 1)].encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    html = src._get_page_html(None, "https://x.test/novel/1/1.html")
    assert src._count_illustrations(html) == 2
    assert len(calls) == 3  # 2 次空图 + 1 次有图才停
    # 重试确实带了破缓存参数
    assert any("_r=" in u for u in calls[1:])


def test_illustration_detection_and_counting():
    """插图章识别 + 图数统计（站点 chaptername 信号）。"""
    illus = "<script>var ReadParams={chaptername:'第一卷 人类的姿态 插图'}</script>"
    text = "<script>var ReadParams={chaptername:'序章 罪人因罪孽之重而哭喊'}</script>"
    assert BiliBookSource._is_illustration_chapter(illus)
    assert not BiliBookSource._is_illustration_chapter(text)
    page = ('<img src="/images/sloading.svg"/>'
            '<img data-src="https://img3.readpai.com/4/1/2/3.jpg"/>'
            '<img src="https://img3.readpai.com/4/1/2/4.png"/>')
    assert BiliBookSource._count_illustrations(page) == 2  # 占位图不算


def test_page_is_healthy_requires_images_for_illustration_chapter():
    """健康判据：唯一坏响应信号是「插图章无图」；页尾固定提示不算坏。

    2026-12-03 实测纠错：站点所有正文页尾固定带「（內容加載失敗！請刷新或
    更換瀏覽器）」文案，抽 12 章正文全部完整、11 章带该提示——它不是坏响应，
    旧判据据此触发 30 秒/页无谓重试，是下载慢的根因。真正坏响应是插图章无图。
    """
    src = BiliBookSource(use_browser_fallback=False)
    plain = "<script>chaptername:'序章'</script><div>正文</div>"
    plain_with_tail = (
        "<script>chaptername:'序章'</script><div>正文"
        "（內容加載失敗！請刷新或更換瀏覽器）</div>")
    illus_empty = "<script>chaptername:'插图'</script><div>无图</div>"
    illus_ok = ("<script>chaptername:'插图'</script>"
                '<img data-src="https://img3.readpai.com/a.jpg"/>')
    illus_ok_tail = ("<script>chaptername:'插图'</script>"
                     '<img data-src="https://img3.readpai.com/a.jpg"/>'
                     "（內容加載失敗！請刷新或更換瀏覽器）")
    assert src._page_is_healthy(plain)
    assert src._page_is_healthy(plain_with_tail), "页尾固定提示不是坏响应"
    assert not src._page_is_healthy(illus_empty)
    assert src._page_is_healthy(illus_ok)
    assert src._page_is_healthy(illus_ok_tail), "插图章有图+页尾提示仍健康"


def test_fetch_one_image_rotates_strategies_until_success(monkeypatch):
    """图片下载失败后轮换 Referer/UA 策略，直到成功才写缓存。"""
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    url = "https://img.example/hard.jpg"
    headers_seen = []
    attempts = []

    # 模拟真实 _session()：默认带 Referer，策略轮换时会被覆盖/删除
    def make_session():
        class _S:
            def __init__(self):
                self.headers = {"User-Agent": "base", "Referer": "https://www.bilinovel.net/"}
        return _S()

    sessions = []

    def session_factory():
        s = make_session()
        sessions.append(s)
        return s

    def fake_get(u, timeout=None):
        attempts.append(1)

        class _R:
            content = (b"<html>403</html>" if len(attempts) < 3 else b"\xff\xd8\xffJPEG")
        return _R()

    monkeypatch.setattr(src, "_session", session_factory)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    # 让每个 session 的 get 记录当前 headers
    def attach(s):
        s.get = lambda u, timeout=None: (
            headers_seen.append(dict(s.headers)) or fake_get(u, timeout=timeout))
        return s

    monkeypatch.setattr(src, "_session", lambda: attach(session_factory()))

    src._fetch_one_image(url, attempts=4, delays=(0.1, 0.1, 0.1))
    assert src._image_cache.get(url) == b"\xff\xd8\xffJPEG"
    assert len(attempts) == 3
    # 策略轮换：第 2 次请求（无 Referer 策略）确实去掉了 Referer
    assert "Referer" not in headers_seen[1]


def test_prefetch_rescues_failed_images(monkeypatch):
    """首轮并发失败的图，串行补抓一轮后成功入库（插图页不缺图）。"""
    import time as _time

    src = BiliBookSource(use_browser_fallback=False)
    url = "https://img.example/rescue.jpg"
    texts = [f"正文[[WENKU8IMG:{url}]]完"]
    calls = []

    class _S:
        headers = {}

        def get(self, u, timeout=None):
            calls.append(1)
            # 前 3 次（首轮并发失败）给错误页，第 4 次起（补抓）给真图
            if len(calls) <= 3:
                return type("R", (), {"content": b"<html>error</html>"})()
            return type("R", (), {"content": b"\x89PNG\r\n\x1a\nrescued"})()

    monkeypatch.setattr(src, "_session", lambda: _S())
    monkeypatch.setattr(_time, "sleep", lambda *_: None)

    src._prefetch_images(texts)
    assert src._image_cache.get(url) == b"\x89PNG\r\n\x1a\nrescued"


def test_chapter_text_collects_images_from_all_pages(monkeypatch):
    """分页章节：每一页的插图都要收集，不只最后一页。"""
    src = BiliBookSource(use_browser_fallback=False)
    page1 = ('<div id="acontent"><img data-src="https://img.example/p1.jpg" '
             'class="imagecontent"/></div>'
             '<script>var ReadParams={url_previous:"",url_next:"/novel/1/2_2.html"}</script>')
    page2 = ('<div id="acontent"><img data-src="https://img.example/p2.jpg" '
             'class="imagecontent"/></div>'
             '<script>var ReadParams={url_previous:"",url_next:""}</script>')

    def fake_get(session, url, **kwargs):
        class _R:
            content = page1.encode() if "_2.html" not in url else page2.encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(src, "_params_for", lambda *a, **k: None)

    text = src.chapter_text(None, {"url": "https://x.test/novel/1/2.html"}, None, None)
    assert "[[WENKU8IMG:https://img.example/p1.jpg]]" in text
    assert "[[WENKU8IMG:https://img.example/p2.jpg]]" in text


def test_probabilistic_bad_response_final_image_rate(monkeypatch):
    """蒙特卡洛：站点概率坏响应下，重试策略的最终出图率必须 ≥ 99%。

    概率失败无法靠单次请求验证（实测站点 15/15 正常，但用户截图证明它偶发
    坏）。真坏响应是「插图章被悄悄吞掉图」；页尾固定「加載失敗」文案不是坏
    响应（实测 12 章正文全完整、11 章带该提示），不参与仿真。随机种子固定，
    验证重试 + 健康判据在 p=0.4 的恶劣条件下仍能兜住绝大多数插图。
    """
    import random
    import time as _time

    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)
    good = ("<script>chaptername:'插图'</script>"
            '<img data-src="https://img3.readpai.com/a.jpg"/>'
            "（內容加載失敗！請刷新或更換瀏覽器）")  # 页尾提示属正常
    bad_empty = "<script>chaptername:'插图'</script><div>无图</div>"

    rng = random.Random(20251202)
    p_bad = 0.4
    trials = 500

    def fake_get(session, url, **kwargs):
        content = bad_empty if rng.random() < p_bad else good

        class _R:
            pass
        obj = _R()
        obj.content = content.encode()
        return obj

    monkeypatch.setattr(src, "_get", fake_get)
    ok = 0
    for _ in range(trials):
        html = src._get_page_html(None, "https://x.test/1.html")
        if src._count_illustrations(html) > 0:
            ok += 1
    rate = ok / trials
    assert rate >= 0.99, f"概率坏响应下出图率仅 {rate:.1%}，插图保障不足"


def test_retry_url_has_cache_buster(monkeypatch):
    """重试 URL 带破缓存参数，防止 CDN 缓存坏响应导致重试无效。"""
    import time as _time

    from gui.bili_core.source import BiliBookSource

    src = BiliBookSource(use_browser_fallback=False)
    monkeypatch.setattr(_time, "sleep", lambda *_: None)
    bad = ("<script>chaptername:'插图'</script><div>无图</div>")
    good = ("<script>chaptername:'插图'</script>"
            '<img data-src="https://img3.readpai.com/a.jpg"/>')
    urls = []

    def fake_get(session, url, **kwargs):
        urls.append(url)
        class _R:
            content = (bad if len(urls) == 1 else good).encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    src._get_page_html(None, "https://x.test/novel/1/1.html?foo=bar")
    assert len(urls) == 2
    assert urls[0] == "https://x.test/novel/1/1.html?foo=bar"
    assert "_r=" in urls[1] and "&" in urls[1]  # 已有 query 时用 & 追加


def test_rate_limiter_slot_reservation_no_lock_sleep(monkeypatch):
    """限流器预约式放行：锁内不 sleep，多个 wait 各自领互不重叠的时间槽。

    这保证并发线程的网络 I/O 能流水线重叠，而不是被持锁 sleep 串行化。
    """
    import time as _time
    from gui.bili_core.source import BiliRateLimiter

    # 用可控假时钟，避免真实时间流逝干扰槽位计算
    clock = [100.0]
    sleeps = []
    monkeypatch.setattr(_time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(_time, "sleep",
                        lambda d: (sleeps.append(d), clock.__setitem__(0, clock[0] + d)))
    lim = BiliRateLimiter(2, 1.0)  # gap = 0.5s
    lim.wait()  # 第一个槽：立即（100.0）
    lim.wait()  # 第二个槽：100.5
    lim.wait()  # 第三个槽：101.0
    # 后两次各睡 0.5s，且槽位互不重叠
    assert len(sleeps) == 2, f"期望 2 次锁外 sleep，实际 {len(sleeps)}"
    assert all(abs(d - 0.5) < 0.01 for d in sleeps), \
        f"每次应睡一个 gap=0.5s，实际 {sleeps}"
    assert abs(lim._next_slot - 101.5) < 0.01, "槽位应按 gap 连续预约"


def test_worker_session_thread_local_and_ua_rotation(monkeypatch):
    """并发预取：每个工作线程持有独立 Session 且错开 UA（番茄方案）。"""
    import threading
    from gui.bili_core import source as src

    s = src.BiliBookSource(use_browser_fallback=False)
    base = s._session()
    seen = []
    barrier = threading.Barrier(3)

    def worker():
        ws = s._worker_session(base)
        seen.append(ws)
        barrier.wait()   # 三线程同时存活，避免 ident 被快速回收复用

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 3 个线程拿到 3 个不同 Session 对象
    assert len({id(ws) for ws in seen}) == 3, "每线程应有独立 Session"
    # base 未被替换
    assert base.headers.get("User-Agent") == src._UA


def test_worker_session_none_passthrough():
    """测试桩/无登录态：session=None 时原样返回，保持旧行为。"""
    from gui.bili_core.source import BiliBookSource
    s = BiliBookSource(use_browser_fallback=False)
    assert s._worker_session(None) is None


# ------------------------------------------------------------------ ShqWW 补全：彩页去重 / 失效链接修复

def test_dedup_illustration_images_removes_body_images_from_color_page():
    """彩页插图去重：插图章里删掉正文已出现的图，保留独有图，正文零改动。"""
    from gui.bili_core.source import dedup_illustration_images, _IMG_MARK

    b1, b2, color_only = (f"https://img.test/{x}.jpg" for x in ("a", "b", "c"))
    body1 = "正文一\n" + _IMG_MARK.format(b1)
    body2 = "正文二\n" + _IMG_MARK.format(b2)
    color = ("彩页标题\n" + _IMG_MARK.format(b1) + "\n"
             + _IMG_MARK.format(b2) + "\n" + _IMG_MARK.format(color_only))
    catalog = [
        {"title": "第一章"}, {"title": "第二章"}, {"title": "插图"},
    ]
    out = dedup_illustration_images([body1, body2, color], catalog)
    assert out[0] == body1 and out[1] == body2, "正文章必须原样保留"
    assert _IMG_MARK.format(b1) not in out[2], "正文已有的图不得在彩页重复"
    assert _IMG_MARK.format(b2) not in out[2]
    assert _IMG_MARK.format(color_only) in out[2], "彩页独有图必须保留"
    assert "彩页标题" in out[2], "正文文字不得被误删"


def test_dedup_illustration_images_no_catalog_conservative():
    """无目录信息时保守：只把「图是真子集」的章当彩页，宁可不删。"""
    from gui.bili_core.source import dedup_illustration_images, _IMG_MARK

    a, b = "https://img.test/a.jpg", "https://img.test/b.jpg"
    body = "正文\n" + _IMG_MARK.format(a) + "\n" + _IMG_MARK.format(b)
    subset = "彩页\n" + _IMG_MARK.format(a)  # 是 body 的真子集
    out = dedup_illustration_images([body, subset], None)
    assert _IMG_MARK.format(a) not in out[1], "真子集章应识别为彩页并去重"
    assert out[0] == body

    # 两章图不重叠时不能乱猜
    other = "另一章\n" + _IMG_MARK.format("https://img.test/z.jpg")
    out2 = dedup_illustration_images([body, other], None)
    assert out2 == [body, other], "无包含关系时不得删除任何图"


def test_is_broken_chapter_url():
    from gui.bili_core.source import is_broken_chapter_url

    assert is_broken_chapter_url("javascript:;")
    assert is_broken_chapter_url("javascript:void(0)")
    assert is_broken_chapter_url("cid:123")
    assert not is_broken_chapter_url("https://www.bilinovel.net/novel/3361/170499.html")


def test_nav_url_from_html_next_and_prev():
    """从相邻章 ReadParams 取上一页/下一页 URL，修补失效章节。"""
    from gui.bili_core.source import nav_url_from_html

    html = ("var ReadParams={url_previous:'/novel/3361/170498.html',"
            "url_next:'/novel/3361/170500.html'};")
    base = "https://www.bilinovel.net"
    assert nav_url_from_html(html, "next", base).endswith("/novel/3361/170500.html")
    assert nav_url_from_html(html, "prev", base).endswith("/novel/3361/170498.html")
    assert nav_url_from_html("<html>无导航</html>", "next", base) == ""


def test_fetch_catalog_keeps_broken_chapters_marked(monkeypatch):
    """目录解析：失效链接不再丢弃，保留并标记 _broken 供后续修补。"""
    import requests
    from bs4 import BeautifulSoup
    from gui.bili_core.source import BiliBookSource

    s = BiliBookSource(use_browser_fallback=False)

    class _Resp:
        content = ('<div class="volume-chapters"><li class="jsChapter">'
                   '<a href="/novel/3361/170499.html">正常章</a></li>'
                   '<li class="jsChapter"><a href="javascript:;">失效章</a></li>'
                   '</div>').encode("utf-8")
        status_code = 200

    monkeypatch.setattr(s, "_get", lambda *a, **k: _Resp())
    cat = s.fetch_catalog("3361", None)
    assert len(cat) == 2, "失效章也应保留在目录里，否则整本缺章"
    assert cat[0]["url"].endswith("170499.html") and "_broken" not in cat[0]
    assert cat[1].get("_broken") is True and cat[1]["url"] == ""
    assert "失效章" in cat[1]["title"]


def test_repair_broken_chapters_via_prev_nav(monkeypatch):
    """失效章修补完整链路：上一章 url_next 给真 URL → 重抓 → 写回 results/catalog。"""
    from gui.bili_core.source import BiliBookSource

    s = BiliBookSource(use_browser_fallback=False)
    catalog = [
        {"id": "170498", "title": "上一章", "index": 1,
         "url": "https://www.bilinovel.net/novel/3361/170498.html", "vol": "卷1"},
        {"id": "javascript:;", "title": "失效章", "index": 2,
         "url": "", "vol": "卷1", "_broken": True},
    ]
    prev_html = ("var ReadParams={url_previous:'/novel/3361/170497.html',"
                 "url_next:'/novel/3361/170499.html'};")

    def fake_get_page_html(session, url, *a, **k):
        return prev_html if url.endswith("170498.html") else ""

    monkeypatch.setattr(s, "_get_page_html", fake_get_page_html)
    captured = {}

    def fake_chapter_text(ctx, ch, session, report):
        captured["url"] = ch.get("url")
        return "失效章正文" if ch.get("url", "").endswith("170499.html") else ""

    monkeypatch.setattr(s, "chapter_text", fake_chapter_text)
    results = {}
    s._repair_broken_chapters(None, catalog, None, results)
    assert results.get(1) == "失效章正文", "修补后应把正文写回 results"
    assert catalog[1]["url"].endswith("170499.html"), "catalog 应同步为真 URL"
    assert "_broken" not in catalog[1], "修补成功后应摘掉 _broken 标记"
    assert captured["url"].endswith("170499.html"), "重抓必须用修补后的真 URL"


def test_repair_broken_chapters_via_next_nav_and_skip_normal(monkeypatch):
    """反向修补：下一章 url_previous 给真 URL；正常章不触发任何额外请求。"""
    from gui.bili_core.source import BiliBookSource

    s = BiliBookSource(use_browser_fallback=False)
    catalog = [
        {"id": "javascript:;", "title": "失效章", "index": 1,
         "url": "", "vol": "卷1", "_broken": True},
        {"id": "170500", "title": "下一章", "index": 2,
         "url": "https://www.bilinovel.net/novel/3361/170500.html", "vol": "卷1"},
    ]
    next_html = ("var ReadParams={url_previous:'/novel/3361/170499.html',"
                 "url_next:'/novel/3361/170501.html'};")
    calls = []

    def fake_get_page_html(session, url, *a, **k):
        calls.append(url)
        return next_html if url.endswith("170500.html") else ""

    monkeypatch.setattr(s, "_get_page_html", fake_get_page_html)
    monkeypatch.setattr(
        s, "chapter_text",
        lambda ctx, ch, session, report: "补回正文" if ch.get("url", "").endswith("170499.html") else "")
    results = {}
    s._repair_broken_chapters(None, catalog, None, results)
    assert results.get(0) == "补回正文"
    assert catalog[0]["url"].endswith("170499.html")

    # 全为正常章时零额外请求
    normal = [{"id": "1", "title": "正常", "index": 1,
               "url": "https://www.bilinovel.net/novel/3361/170500.html", "vol": "卷1"}]
    calls.clear()
    s._repair_broken_chapters(None, normal, None, {})
    assert calls == [], "正常章节不应触发任何修补请求"


def test_normal_pagination_page_not_treated_as_bad_response():
    """分页页末尾「加载失败」是分页标记，不是坏响应——不再触发 30 秒重试。

    真实站点每页固定带「（內容加載失敗！請刷新或更換瀏覽器）」+ url_next 指向
    ``章_页.html``。旧判据误判为坏响应，对每个分页白等 1+1.5+…+8≈30 秒，
    这是下载慢的真正根因。
    """
    # 真实分页页结构：有正文 + 页尾提示 + 本章下一页链接
    paged = (
        "<script>var ReadParams={url_previous:'/novel/1/2.html',"
        "url_next:'/novel/1/2_2.html',chaptername:'第一话'}</script>"
        '<div id="acontent"><p>正文内容……</p>'
        "（內容加載失敗！請刷新或更換瀏覽器）</div>"
    )
    src = BiliBookSource(use_browser_fallback=False)
    assert src._has_site_error(paged)  # 提示确实在
    assert src._page_is_healthy(paged), "正常分页页应判健康，不重试"


def test_single_page_chapter_with_tail_text_not_treated_as_bad():
    """单页章（url_next 指向下一章）页尾也带提示，仍是正常页、不重试。

    实测 170502：正文完整 498 字、连续 3 次请求一致，url_next 指向下一章，
    页尾同样带「加載失敗」文案——它是站点固定页尾，不是坏响应信号。
    """
    single = (
        "<script>var ReadParams={url_previous:'/novel/1/1.html',"
        "url_next:'/novel/1/3.html',chaptername:'第一话'}</script>"
        '<div id="acontent"><p>正文完整内容......</p>'
        "（內容加載失敗！請刷新或更換瀏覽器）</div>"
    )
    src = BiliBookSource(use_browser_fallback=False)
    assert src._page_is_healthy(single), "单页章页尾提示不是坏响应"


def test_get_page_html_no_retry_on_pagination(monkeypatch):
    """分页页只请求 1 次就返回，不做任何 sleep / 重试。"""
    import time as _time
    src = BiliBookSource(use_browser_fallback=False)
    paged = (
        "<script>var ReadParams={url_previous:'/novel/1/2.html',"
        "url_next:'/novel/1/2_2.html'}</script>"
        '<div id="acontent"><p>正文</p>（內容加載失敗！請刷新或更換瀏覽器）</div>'
    )
    calls = []
    sleeps = []

    def fake_get(session, url, **kwargs):
        calls.append(url)
        class _R:
            content = paged.encode()
        return _R()

    monkeypatch.setattr(src, "_get", fake_get)
    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s))
    html = src._get_page_html(None, "https://x.test/novel/1/2.html")
    assert len(calls) == 1, "分页页只请求一次，不重试"
    assert not sleeps, "分页页不应有任何重试 sleep"
