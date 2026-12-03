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


# ---------------------------------------------------------------- 内置预置书源

def test_preset_sources_loadable():
    """内置预置书源资源可被加载，且恰好是实测可用的两个站。"""
    from plugins.legado_source_plugin import load_preset_sources

    presets = load_preset_sources()
    names = {s.get("bookSourceName") for s in presets}
    assert "轻小说百科" in names
    assert "轻之文库" in names


def test_preset_sources_have_no_critical_js_rules():
    """关键链路（搜索/目录/章节名/正文）都不能用 JS——本内核不支持。

    轻之文库原始书源的 chapterName 是 JS 规则（拼卷名），已改写为纯
    getter「text」，既保留真实章节名又不依赖 JS，此处一并守护。
    """
    from plugins.legado_source_plugin import load_preset_sources

    def has_js(v):
        s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        return "<js>" in s or "@js:" in s or "js:" in s

    for src in load_preset_sources():
        rs = src.get("ruleSearch", {})
        rt = src.get("ruleToc", {})
        rc = src.get("ruleContent", {})
        # 关键字段必须存在且不含 JS
        assert src.get("searchUrl") and not has_js(src.get("searchUrl"))
        for k in ("bookList", "name", "bookUrl"):
            assert rs.get(k) and not has_js(rs.get(k)), f"{src['bookSourceName']} 搜索.{k}"
        assert rt.get("chapterList") and not has_js(rt.get("chapterList"))
        assert rt.get("chapterUrl") and not has_js(rt.get("chapterUrl"))
        # 章节名也必须无 JS，否则会退化成「第N章」
        assert rt.get("chapterName") and not has_js(rt.get("chapterName"))
        assert rc.get("content") and not has_js(rc.get("content"))


def test_preset_import_dedup(monkeypatch):
    """一键导入把预置源写入存储；重复导入不会覆盖/重复。"""
    import plugins.legado_source_plugin as plugin_mod

    fake_store = SourceStore(FakeDataStore())
    monkeypatch.setattr(plugin_mod, "SourceStore", lambda *a, **k: fake_store)
    presets = plugin_mod.load_preset_sources()

    first = fake_store.add_json(json.dumps(presets, ensure_ascii=False), "内置推荐")
    assert set(first["added"]) == {s["bookSourceName"] for s in presets}
    second = fake_store.add_json(json.dumps(presets, ensure_ascii=False), "内置推荐")
    assert second["added"] == []
    assert len(second["skipped"]) == len(presets)


# ---------------------------------------------------------------- 下载选项对齐

def test_enqueue_uses_download_dialog_with_full_options(qt_app_session, monkeypatch):
    """书源页下载必须弹公共 DownloadDialog，选项与文库8/哔哩一致。"""
    import plugins.legado_source_plugin as plugin_mod
    import gui.download_dialog as dd

    # 轻量 mw：只提供书源页 _enqueue 需要的三个属性
    class FakeStore:
        def settings_get(self, key, default=None):
            return default

    added = {}

    class FakeQueue:
        def add_task(self, book, save_dir, fmt, options=None):
            added.update(book=book, save_dir=save_dir, fmt=fmt, options=options or {})

    class FakeMW:
        store = FakeStore()
        queue_view = FakeQueue()

        @staticmethod
        def resolve_save_dir(source=""):
            return f"/tmp/{source}"

    # 让 DownloadDialog 走「接受」并吐出与文库8/哔哩同款全套选项
    full_options = {
        "start_chapter": 3, "end_chapter": 50,
        "filename_template": "{title}_自定义",
        "chapter_font": "builtin:xxx", "volume_font": "builtin:yyy",
        "chapter_color": "#123456", "volume_color": "#654321",
        "colorize_dialogue": True, "smart_art": False,
        "chapter_hero": True, "hero_mode": "fixed", "hero_fixed": "k1",
        "chapter_tail": True, "tail_mode": "rotate", "tail_fixed": "",
    }
    monkeypatch.setattr(dd.DownloadDialog, "exec", lambda self, *_a, **_k: 1)
    monkeypatch.setattr(dd.DownloadDialog, "format", lambda self: "epub")
    monkeypatch.setattr(dd.DownloadDialog, "options", lambda self: dict(full_options))

    page = plugin_mod.LegadoSourcePage(FakeMW())
    try:
        book = {"id": "https://x.test/book/1", "title": "测试书", "source": "legado"}
        page._results = [book]
        # 构造一个选中项指向该书
        from PySide6.QtWidgets import QListWidgetItem
        from PySide6.QtCore import Qt
        lw = QListWidgetItem("测试书")
        lw.setData(Qt.UserRole, book)
        page.result_list.addItem(lw)
        page.result_list.setCurrentItem(lw)

        # 选中一个书源（否则 _current_source 为空）
        fake_store = SourceStore(FakeDataStore())
        fake_store.add_json(json.dumps(SOURCE))
        page.store = fake_store
        page._reload_sources()
        page.source_list.setCurrentRow(0)

        page._enqueue()
    finally:
        page.deleteLater()

    assert added["fmt"] == "epub"
    assert added["save_dir"] == "/tmp/legado"
    assert added["options"]["legado_source"] == "测试源"
    # 关键：对话框的全部选项原样透传，与文库8/哔哩一致
    for k, v in full_options.items():
        assert added["options"][k] == v, f"选项 {k} 未透传"
