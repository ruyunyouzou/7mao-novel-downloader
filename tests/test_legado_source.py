# -*- coding: utf-8 -*-
"""通用阅读书源内核回归测试（全离线，不访问第三方站点）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from plugins.vendor.legado_lite.engine import (  # noqa: E402
    RuleEngine, parse_request_url,
)
from plugins.vendor.legado_lite.source import LegadoBookSource  # noqa: E402
from plugins.vendor.legado_lite.store import SourceStore  # noqa: E402
from plugins.legado_source_plugin import LegadoDownloader  # noqa: E402


DETAIL_HTML = """
<html><body>
<h1>测试轻小说</h1>
<div class="text-body-tertiary">测试作者</div>
<div class="card-body"><p>这是一本用于测试的书。</p></div>
<img class="w-100 h-100" src="/cover.jpg">
<ul class="chapter-list">
  <li><a href="/c/1">第一卷</a></li>
  <li><a href="/c/2">第二章</a></li>
</ul>
</body></html>
"""

CHAPTER_HTML = """
<div class="card-body"><p>第一段正文</p><p>第二段正文</p></div>
"""

SOURCE = {
    "bookSourceName": "测试源",
    "bookSourceUrl": "https://example.test",
    "searchUrl": "/search?q={{key}}&p={{page}}",
    "ruleSearch": {
        "bookList": "class.book-item",
        "name": "text",
        "bookUrl": "href",
    },
    "ruleBookInfo": {
        "name": "h1@text",
        "author": ".text-body-tertiary.0@text",
        "intro": "class.card-body.0@text",
        "coverUrl": "https://example.test{{@@class.w-100 h-100.0@src}}",
    },
    "ruleToc": {
        "chapterList": "class.chapter-list@a",
        "chapterName": "text",
        "chapterUrl": "href",
    },
    "ruleContent": {"content": "class.card-body.0@html"},
}


class FakeResp:
    def __init__(self, text):
        self.content = text.encode("utf-8")
        self.encoding = "utf-8"
        self.status_code = 200

    def raise_for_status(self):
        return None


class FakeSession:
    def __init__(self, mapping):
        self.mapping = mapping

    def request(self, method, url, **kwargs):
        return FakeResp(self.mapping.get(url, ""))

    def get(self, url, **kwargs):
        return FakeResp(self.mapping.get(url, ""))


# ---------------------------------------------------------------- 规则引擎

def test_default_selector_index_and_getter():
    e = RuleEngine(SOURCE)
    assert e.eval("h1@text", DETAIL_HTML) == "测试轻小说"
    assert e.eval(".text-body-tertiary.0@text", DETAIL_HTML) == "测试作者"
    assert e.eval("class.card-body.0@text", DETAIL_HTML) == "这是一本用于测试的书。"


def test_template_and_placeholder():
    e = RuleEngine(SOURCE)
    url = e.eval("https://example.test{{@@class.w-100 h-100.0@src}}", DETAIL_HTML)
    assert url == "https://example.test/cover.jpg"
    assert e.expand("{{key}}-{{page}}", {"key": "轻小说", "page": 2}) == "轻小说-2"


def test_regex_replace_and_connector():
    e = RuleEngine(SOURCE)
    assert e.eval("text##测试##示例", "<div>这是一本用于测试的书。</div>") == \
        "这是一本用于示例的书。"
    assert e.eval("h9@text||h1@text", DETAIL_HTML) == "测试轻小说"
    values = e.eval("h1@text&&.text-body-tertiary@text", DETAIL_HTML, as_list=True)
    assert values == ["测试轻小说", "测试作者"]


def test_jsonpath_and_xpath():
    e = RuleEngine(SOURCE)
    data = {"data": {"list": [{"name": "A"}, {"name": "B"}]}}
    assert e.eval("$.data.list[*].name", data, as_list=True) == ["A", "B"]
    assert e.eval("//h1/text()", DETAIL_HTML) == "测试轻小说"


def test_parse_request_url():
    url, opts = parse_request_url('https://x.test/a?b=1,{"charset":"gbk","method":"POST"}')
    assert url == "https://x.test/a?b=1"
    assert opts["charset"] == "gbk"
    assert opts["method"] == "POST"


def test_eval_nodes_supports_chain():
    e = RuleEngine(SOURCE)
    src = LegadoBookSource(SOURCE)
    nodes = src._list_nodes("class.chapter-list@a", DETAIL_HTML)
    assert len(nodes) == 2
    assert e.eval_field("text", nodes[0]) == "第一卷"
    assert e.eval_field("href", nodes[0]) == "/c/1"


# ---------------------------------------------------------------- 书源存储

class FakeDataStore:
    def __init__(self):
        self.data = {}

    def settings_get(self, key, default=None):
        return self.data.get(key, default)

    def settings_set(self, key, value):
        self.data[key] = value


def test_store_import_toggle_remove():
    store = SourceStore(FakeDataStore())
    stat = store.add_json(json.dumps([SOURCE]), "test.json")
    assert stat["added"] == ["测试源"]
    assert len(store.enabled()) == 1
    assert store.set_enabled("测试源", False) is True
    assert store.enabled() == []
    again = store.add_json(json.dumps(SOURCE))
    assert again["skipped"] == ["测试源"]
    assert store.remove("测试源") is True
    assert store.all() == []


# ---------------------------------------------------------------- 内核链路

def test_source_fetch_detail_catalog_content():
    mapping = {
        "https://example.test/book/1": DETAIL_HTML,
        "https://example.test/c/1": CHAPTER_HTML,
        "https://example.test/c/2": CHAPTER_HTML,
    }
    session = FakeSession(mapping)
    source = LegadoBookSource(SOURCE)
    detail = source.fetch_detail("https://example.test/book/1", session)
    assert detail["title"] == "测试轻小说"
    assert detail["author"] == "测试作者"
    assert detail["cover"] == "https://example.test/cover.jpg"

    catalog = source.fetch_catalog("https://example.test/book/1", session)
    assert [c["title"] for c in catalog] == ["第一卷", "第二章"]
    assert catalog[0]["url"] == "https://example.test/c/1"

    ctx = {}
    texts = source.prefetch_texts(ctx, catalog, session)
    assert len(texts) == 2
    assert "第一段正文" in texts[0]
    assert source.chapter_text(ctx, catalog[0], session, None) == texts[0]


def test_downloader_supports():
    d = LegadoDownloader()
    assert d.supports({"source": "legado"}) is True
    assert d.supports({"source": "qimao"}) is False


def test_downloader_reports_missing_source(monkeypatch):
    from plugins.vendor import legado_lite

    monkeypatch.setattr(legado_lite, "SourceStore", lambda *a, **k: SourceStore(FakeDataStore()))
    import plugins.legado_source_plugin as plugin_mod
    monkeypatch.setattr(plugin_mod, "SourceStore", lambda *a, **k: SourceStore(FakeDataStore()))

    result = LegadoDownloader().download(
        "https://example.test/book/1", "/tmp", "txt", None)
    assert result.success is False
    assert "没有可用的阅读书源" in result.message


def test_downloader_reuses_build_txt(monkeypatch):
    calls = {}

    def fake_build_txt(**kwargs):
        calls.update(kwargs)
        return {
            "file_path": "/tmp/book.epub", "title": "测试轻小说",
            "chapters": 2, "total": 2, "author": "测试作者",
        }

    import gui.qimao_core as core
    monkeypatch.setattr(core, "build_txt", fake_build_txt)

    fake_store = SourceStore(FakeDataStore())
    fake_store.add_json(json.dumps(SOURCE))
    import plugins.legado_source_plugin as plugin_mod
    monkeypatch.setattr(plugin_mod, "SourceStore", lambda *a, **k: fake_store)
    monkeypatch.setattr(plugin_mod.DataStore, "settings_get", lambda self, k, d=None: d)

    class EmptySession:
        def get(self, *a, **k):
            return FakeResp("")

    monkeypatch.setattr(plugin_mod.requests, "Session", EmptySession)

    result = LegadoDownloader().download(
        "https://example.test/book/1", "/tmp", "epub", None,
        legado_source="测试源", title="测试轻小说")
    assert result.success is True
    assert result.file_path == "/tmp/book.epub"
    assert calls["fmt"] == "epub"
    assert calls["source"].source_key == "legado"
    assert calls["title_hint"] == "测试轻小说"
