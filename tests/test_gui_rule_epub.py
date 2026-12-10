# -*- coding: utf-8 -*-
"""GUI规则功能离线回归：外部乱 EPUB → 本软件 EPUB 规则重建。

全程不访问网络：用 ebooklib 现场造一本带外部 CSS / 章题图 / 章尾图 /
正文插图的「乱 EPUB」，验证解析层丢弃装饰、保留正文与插图，
以及 build_txt 重建后题图尾图/字体/对话高亮全部按 GUI 规则重新注入。
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PIL import Image  # noqa: E402

PNG_BYTES = None


def _png() -> bytes:
    global PNG_BYTES
    if PNG_BYTES is None:
        buf = io.BytesIO()
        Image.new("RGB", (4, 4), (200, 30, 30)).save(buf, format="PNG")
        PNG_BYTES = buf.getvalue()
    return PNG_BYTES


def _make_messy_epub(path: Path) -> None:
    """造一本典型的「乱」EPUB：外部样式 + 章题图 + 章尾图 + 正文插图。"""
    from ebooklib import epub

    book = epub.EpubBook()
    book.set_identifier("gui_rule_fixture_001")
    book.set_title("外部乱书")
    book.set_language("zh-CN")
    book.add_author("外部作者")
    book.set_cover("cover.png", _png())

    # 外部 CSS：酸性绿背景 + 红色字，重建后必须彻底消失
    css = epub.EpubItem(
        uid="external_css", file_name="styles/external.css",
        media_type="text/css",
        content=b"body { background: lime; color: red; } .weird { font-size: 99px; }",
    )
    book.add_item(css)

    img = epub.EpubItem(
        uid="inner_img", file_name="Images/inner.png",
        media_type="image/png", content=_png(),
    )
    book.add_item(img)

    c1 = epub.EpubHtml(title="第一章 外部书", file_name="chap1.xhtml", lang="zh-CN")
    c1.add_item(css)
    c1.content = """<html><head><title>第一章 外部书</title></head><body>
<div class="chapter-hero"><p>DECOR_HERO_TEXT</p></div>
<h1>第一章 外部书</h1>
<p>这是第一段正文。</p>
<p><img src="Images/inner.png" alt="正文插图"/></p>
<p>这是第二段正文。</p>
<div class="chapter-tail"><p>DECOR_TAIL_TEXT</p></div>
</body></html>"""
    book.add_item(c1)

    c2 = epub.EpubHtml(title="第二章 继续", file_name="chap2.xhtml", lang="zh-CN")
    c2.add_item(css)
    c2.content = """<html><head><title>第二章 继续</title></head><body>
<div class="chapter-header-img"><p>DECOR_HERO_TEXT_2</p></div>
<h2>第二章 继续</h2>
<p>第二章的正文内容。</p>
<div class="chapter-footer-img"><p>DECOR_TAIL_TEXT_2</p></div>
</body></html>"""
    book.add_item(c2)

    book.toc = (c1, c2)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", c1, c2]
    epub.write_epub(str(path), book)


@pytest.fixture()
def messy_epub(tmp_path: Path) -> Path:
    path = tmp_path / "乱书.epub"
    _make_messy_epub(path)
    return path


# ---------------------------------------------------------------- 解析层
def test_parse_external_epub_keeps_content_drops_decor(messy_epub: Path) -> None:
    from gui.gui_rule_epub import parse_external_epub

    source = parse_external_epub(str(messy_epub))
    assert source._title == "外部乱书"
    assert source._author == "外部作者"
    assert source.chapter_count == 2
    assert source.cover_bytes.startswith(b"\x89PNG")

    catalog = source.fetch_catalog("", None)
    assert catalog[0]["title"] == "第一章 外部书"
    assert catalog[1]["title"] == "第二章 继续"

    body1 = source.chapter_text(None, catalog[0], None, None)
    # 正文保留
    assert "这是第一段正文" in body1
    assert "这是第二段正文" in body1
    # 外部装饰题图/尾图被丢弃
    assert "DECOR_HERO_TEXT" not in body1
    assert "DECOR_TAIL_TEXT" not in body1
    # 正文插图转成 GUI规则标记，且字节可取
    assert "[[WENKU8IMG:" in body1
    marks = [p.split("]]")[0] for p in body1.split("[[WENKU8IMG:")[1:]]
    assert marks and all(source.get_image(m) for m in marks)
    assert source.get_image(marks[0]).startswith(b"\x89PNG")

    body2 = source.chapter_text(None, catalog[1], None, None)
    assert "第二章的正文内容" in body2
    assert "DECOR_HERO_TEXT_2" not in body2
    assert "DECOR_TAIL_TEXT_2" not in body2


def test_parse_missing_file_raises(tmp_path: Path) -> None:
    from gui.gui_rule_epub import parse_external_epub

    with pytest.raises(ValueError, match="EPUB 文件不存在"):
        parse_external_epub(str(tmp_path / "nope.epub"))


# ---------------------------------------------------------------- 重建闭环
def test_build_txt_rebuilds_with_gui_rules(messy_epub: Path, tmp_path: Path) -> None:
    from ebooklib import ITEM_DOCUMENT, ITEM_IMAGE, epub

    from gui.gui_rule_epub import parse_external_epub
    from gui.qimao_core import build_txt

    source = parse_external_epub(str(messy_epub))
    out = tmp_path / "out"
    result = build_txt(
        book_id="gui_rule_test", save_path=str(out), fmt="epub",
        title_hint="外部乱书", source=source,
        chapter_font="builtin:mashan", volume_font="builtin:zhimang",
        colorize_dialogue=True, chapter_hero=False, chapter_tail=False,
        smart_art=False,
    )
    target = Path(result["file_path"])
    assert target.exists() and target.suffix == ".epub"

    rebuilt = epub.read_epub(str(target))
    html_text = ""
    for it in rebuilt.get_items_of_type(ITEM_DOCUMENT):
        html_text += it.get_content().decode("utf-8", "ignore")
    # 新书用 GUI规则的章标题类与对话着色 span
    assert "chapter-title" in html_text
    assert "这是第一段正文" in html_text
    assert "DECOR_HERO_TEXT" not in html_text
    assert "DECOR_TAIL_TEXT" not in html_text

    # 外部 CSS 消失：新书 CSS 里不应有 acid green
    css_text = ""
    for it in rebuilt.get_items():
        if str(it.get_name()).endswith(".css"):
            css_text += it.get_content().decode("utf-8", "ignore")
    assert "lime" not in css_text
    assert "99px" not in css_text

    # 正文插图被内嵌成 EPUB 图片条目
    img_names = [str(it.get_name()) for it in rebuilt.get_items_of_type(ITEM_IMAGE)]
    assert any("w8img" in n for n in img_names), img_names


# ---------------------------------------------------------------- 内核
def test_downloader_forces_epub_and_reports_source(messy_epub: Path, tmp_path: Path) -> None:
    from plugins.gui_rule_plugin import GuiRuleDownloader

    downloader = GuiRuleDownloader()
    assert downloader.supports({"source": "gui_rule"})
    assert not downloader.supports({"source": "qimao"})

    # 即便调用方传 fmt=txt，内核也必须只出 EPUB
    result = downloader.download(
        book_id="gui_rule_test", save_path=str(tmp_path / "out"),
        fmt="txt", gui_rule_path=str(messy_epub), title="外部乱书",
        chapter_hero=False, chapter_tail=False, smart_art=False,
    )
    assert result.success, result.message
    assert result.file_path.endswith(".epub")
    assert result.extra["source"] == "gui_rule"
    assert result.extra["format"] == "epub"
    assert result.extra["gui_rule"] is True


def test_downloader_bad_input_returns_failure(tmp_path: Path) -> None:
    from plugins.gui_rule_plugin import GuiRuleDownloader

    result = GuiRuleDownloader().download(
        book_id="bad", save_path=str(tmp_path),
        gui_rule_path=str(tmp_path / "missing.epub"),
    )
    assert not result.success
    assert "解析外部 EPUB 失败" in result.message


# ---------------------------------------------------------------- UI 接线
def test_dialog_fixed_fmt_locks_epub() -> None:
    from gui.download_dialog import DownloadDialog

    dlg = DownloadDialog(
        {"title": "外部乱书", "source": "gui_rule"},
        fmt="epub", fixed_fmt="epub",
    )
    try:
        assert dlg.format() == "epub"
        assert not dlg.fmt_combo.isEnabled()
        # EPUB 排版选项仍在（这正是 GUI规则要复用的那套规则）
        opts = dlg.options()
        for key in ("chapter_font", "volume_font", "chapter_color", "volume_color",
                    "colorize_dialogue", "smart_art", "chapter_hero", "chapter_tail"):
            assert key in opts
    finally:
        dlg.close()
        dlg.deleteLater()


def test_gui_rule_page_adds_and_queues_epubs(messy_epub: Path, monkeypatch, tmp_path: Path) -> None:
    """独立导航页：添加 EPUB → 入队重建（只做 EPUB，选项透传）。"""
    from gui.datastore import DataStore
    from gui.views.gui_rule_view import GuiRuleView

    class FakeQueue:
        def __init__(self):
            self.tasks = []

        def add_task(self, book, save_path, fmt, options=None):
            self.tasks.append((book, save_path, fmt, options or {}))

    class FakeTabs:
        def setCurrentWidget(self, widget):
            pass

    class FakeMainWindow:
        def __init__(self):
            # 隔离：不能读写真实 ~/.qimao_gui/，避免用户本地设置污染断言
            self.store = DataStore(str(tmp_path / 'store'))
            self.queue_view = FakeQueue()
            self.tabs = FakeTabs()

        def resolve_save_dir(self, source=""):
            return "/tmp/gui_rule_out"

    mw = FakeMainWindow()
    view = GuiRuleView(mw)
    try:
        import gui.views.gui_rule_view as grv
        monkeypatch.setattr(
            grv._fd, "open_files", lambda *a, **k: [str(messy_epub), str(messy_epub)])

        view.add_epubs()
        # 去重：同一路径只入列一次
        assert len(view._paths) == 1
        assert view.btn_start.isEnabled()

        view.start_rebuild()
        assert len(mw.queue_view.tasks) == 1
        book, save_path, fmt, options = mw.queue_view.tasks[0]
        assert book["source"] == "gui_rule"
        assert fmt == "epub"
        assert options["gui_rule_path"] == str(messy_epub)
        for key in ("chapter_font", "volume_font", "colorize_dialogue",
                    "smart_art", "chapter_hero", "chapter_tail"):
            assert key in options
    finally:
        view.close()
        view.deleteLater()


def test_gui_rule_page_theme_and_retranslate(tmp_path: Path) -> None:
    """美化后的页面：跟随深浅主题重绘，语言切换刷新全部文案。"""
    from gui.datastore import DataStore
    from gui.views.gui_rule_view import GuiRuleView

    class FakeMainWindow:
        def __init__(self, base):
            self.store = DataStore(str(base))
            self.queue_view = None
            self.tabs = None

    mw = FakeMainWindow(tmp_path)
    view = GuiRuleView(mw)
    try:
        mw.store.settings_set("theme_mode", "dark")
        view.apply_colors()
        dark_qss = view.styleSheet()
        dark_page = view._palette_data["page"]

        mw.store.settings_set("theme_mode", "light")
        view.apply_colors()
        assert view.styleSheet() != dark_qss
        assert view._palette_data["page"] != dark_page
        assert view._palette_data["page"] == "#f4f2f7"

        # 语言切换后，Hero / 步骤标题 / 空状态 / 按钮文案均被刷新
        view.retranslate()
        for widget in (view.hero_title, view.hero_sub, view.step1, view.step2,
                       view.empty_hint, view.tip,
                       view.btn_add, view.btn_remove, view.btn_clear,
                       view.btn_options, view.btn_start):
            assert widget.text(), "存在未刷新的空文案"
        assert len(view.hero_badges) == 3
        assert all(b.text() for b in view.hero_badges)
    finally:
        view.close()
        view.deleteLater()


def test_gui_rule_plugin_declares_nav(tmp_path: Path) -> None:
    """插件注册独立导航页，并声明 nav.gui_rule 键。"""
    from gui.datastore import DataStore
    from gui.plugin.base import NAV_KEY_PROPERTY
    from plugins.gui_rule_plugin import GuiRulePlugin

    class FakeMainWindow:
        def __init__(self):
            # 隔离：不能读写真实 ~/.qimao_gui/，避免用户本地设置污染断言
            self.store = DataStore(str(tmp_path / 'store'))

    mw = FakeMainWindow()
    views = GuiRulePlugin().register_tabs(mw)
    try:
        assert len(views) == 1
        view = views[0]
        assert view.property(NAV_KEY_PROPERTY) == "nav.gui_rule"
        assert mw.gui_rule_view is view
    finally:
        for view in views:
            view.close()
            view.deleteLater()


def test_plugin_manager_discovers_gui_rule_downloader() -> None:
    from gui.plugin.manager import PluginManager

    pm = PluginManager(str(Path(__file__).resolve().parents[1] / "src" / "plugins"))
    pm.load_all()
    try:
        d = pm.get_downloader({"source": "gui_rule"})
        # 插件由 importlib 以独立模块名加载，不能用测试侧 import 的类做 isinstance
        assert type(d).__name__ == "GuiRuleDownloader"
        assert d.source_key == "gui_rule"
    finally:
        pm.unload_all()


# ---------------------------------------------------------------- 二次重构/题图残留
def test_rebuilt_book_bare_hero_image_dropped(tmp_path: Path) -> None:
    """已重构过的书再次导入：标题前的裸章题图必须丢弃，正文插图保留。"""
    from ebooklib import epub
    from gui.gui_rule_epub import parse_external_epub

    p = tmp_path / "already_rebuilt.epub"
    book = epub.EpubBook()
    book.set_identifier("already")
    book.set_title("已重构书")
    book.set_language("zh")
    book.set_cover("cover.png", _png())
    for uid, name in (("d", "Images/old_hero_1.png"), ("b", "Images/inner_2.png")):
        book.add_item(epub.EpubItem(uid=uid, file_name=name,
                                    media_type="image/png", content=_png()))
    c = epub.EpubHtml(title="第001章 开始", file_name="c1.xhtml")
    # 章题图是裸 img 且无 class，位于章名之前（用户实测的"已重构书"形态）
    c.content = """<html><body>
    <div><img src="Images/old_hero_1.png" alt=""/></div>
    <h2 class="chapter-title">第001章 开始</h2>
    <p>这是正文第一段。</p>
    <p><img src="Images/inner_2.png" alt=""/></p>
    <p>这是正文第二段。</p>
    </body></html>"""
    book.add_item(c)
    book.toc = (c,)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", c]
    epub.write_epub(str(p), book)

    source = parse_external_epub(str(p))
    body = source.chapter_text(None, source.fetch_catalog("", None)[0], None, None)
    assert body.count("[[WENKU8IMG:") == 1  # 只剩正文插图
    assert "这是正文第一段" in body and "这是正文第二段" in body


# ---------------------------------------------------------------- 封面替换
def test_dialog_cover_selector_only_when_allowed(tmp_path: Path) -> None:
    from gui.download_dialog import DownloadDialog

    plain = DownloadDialog({"title": "t", "source": "qimao"}, fmt="epub")
    try:
        assert "cover_path" not in plain.options()
        assert not hasattr(plain, "cover_path_edit")
    finally:
        plain.close()
        plain.deleteLater()

    cover = tmp_path / "cover.png"
    cover.write_bytes(_png())
    dlg = DownloadDialog({"title": "t", "source": "gui_rule"},
                         fmt="epub", fixed_fmt="epub", allow_cover=True)
    try:
        assert hasattr(dlg, "cover_path_edit")
        dlg._cover_path = str(cover)
        assert dlg.options()["cover_path"] == str(cover)
        dlg._clear_cover()
        assert "cover_path" not in dlg.options()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_downloader_uses_custom_cover(messy_epub: Path, tmp_path: Path) -> None:
    from ebooklib import ITEM_IMAGE, epub
    from plugins.gui_rule_plugin import GuiRuleDownloader

    cover = tmp_path / "my_cover.png"
    cover.write_bytes(_png())
    result = GuiRuleDownloader().download(
        book_id="cover_test", save_path=str(tmp_path / "out"),
        gui_rule_path=str(messy_epub), title="外部乱书",
        cover_path=str(cover),
        chapter_hero=False, chapter_tail=False, smart_art=False,
    )
    assert result.success, result.message
    rebuilt = epub.read_epub(result.file_path)
    all_img = [it.get_content() for it in rebuilt.get_items_of_type(ITEM_IMAGE)]
    assert cover.read_bytes() in all_img, "自定义封面未写入输出 EPUB"


# ---------------------------------------------------------------- 保存目录
def test_resolve_save_dir_gui_rule() -> None:
    from gui.main_window import MainWindow

    class Fake:
        default_save_dir = "/d/qimao"
        fanqie_save_dir = "/d/fanqie"
        wenku8_save_dir = "/d/wenku8"
        bilinovel_save_dir = "/d/bili"
        gui_rule_save_dir = "/d/gui_rule"

    assert MainWindow.resolve_save_dir(Fake(), "gui_rule") == "/d/gui_rule"
    assert MainWindow.resolve_save_dir(Fake(), "qimao") == "/d/qimao"


# ---------------------------------------------------------------- 封面超分与预览
def test_gui_rule_cover_group_has_preview_and_hd(tmp_path: Path) -> None:
    """GUI规则封面分组：选图后展示预览 + AI 清晰化/档位/强制按钮齐全。"""
    from PySide6.QtGui import QPixmap
    from PIL import Image, ImageDraw

    from gui.download_dialog import DownloadDialog

    cover = tmp_path / "cover.png"
    im = Image.new("RGB", (120, 160), (30, 40, 80))
    ImageDraw.Draw(im).ellipse([30, 40, 90, 100], fill=(200, 100, 120))
    im.save(cover)

    dlg = DownloadDialog({"title": "t", "source": "gui_rule"},
                         fmt="epub", fixed_fmt="epub", allow_cover=True)
    try:
        assert hasattr(dlg, "cover_preview")
        assert hasattr(dlg, "btn_cover_upscale")
        assert hasattr(dlg, "gui_rule_hd_target_combo")
        assert hasattr(dlg, "gui_rule_hd_force_btn")
        assert not dlg.btn_cover_upscale.isEnabled()  # 未选图时禁用

        # 模拟选图后的联动（不弹文件框）
        dlg._cover_path = str(cover)
        dlg.cover_path_edit.setText(str(cover))
        dlg.btn_cover_upscale.setEnabled(True)
        dlg._refresh_cover_preview_gui_rule()
        assert isinstance(dlg.cover_preview.pixmap(), QPixmap)
        assert not dlg.cover_preview.pixmap().isNull(), "封面预览未显示"
        assert dlg.btn_cover_upscale.isEnabled()

        # 清除后回到占位、按钮禁用
        dlg._clear_cover()
        assert not dlg.btn_cover_upscale.isEnabled()
        assert dlg.cover_preview.text()
        assert "cover_path" not in dlg.options()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_hd_target_sync_includes_gui_rule() -> None:
    """GUI规则档位下拉纳入全局档位配置（与番茄/文库8共用同一设置）。"""
    from gui import cover_hd as chd
    from gui.download_dialog import DownloadDialog

    dlg = DownloadDialog({"title": "t", "source": "gui_rule"},
                         fmt="epub", fixed_fmt="epub", allow_cover=True)
    try:
        combo = dlg.gui_rule_hd_target_combo
        assert combo.count() >= 3
        original = chd.configured_target()
        try:
            idx = combo.findData(chd.TARGET_2K)
            assert idx >= 0
            combo.setCurrentIndex(idx)
            assert chd.configured_target() == chd.TARGET_2K
        finally:
            chd.set_configured_target(original)
    finally:
        dlg.close()
        dlg.deleteLater()


# ---------------------------------------------------------------- 原封面显示
def test_extract_cover_from_wild_epub_without_dc_cover(tmp_path: Path) -> None:
    """用户上传书形态：无 DC:cover、封面 id=cover.jpg，也必须取到原封面。"""
    import zipfile

    from gui.gui_rule_epub import (
        extract_epub_cover_bytes, extract_epub_cover_file, parse_external_epub,
    )

    p = tmp_path / "wild.epub"
    cover = _png()
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>""")
        zf.writestr("OEBPS/content.opf", """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">wild-cover-001</dc:identifier>
    <dc:title>野生封面书</dc:title>
    <dc:language>zh</dc:language>
  </metadata>
  <manifest>
    <item id="cover.jpg" href="Images/cover.jpg" media-type="image/png"/>
    <item id="c1" href="Text/c1.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="c1"/></spine>
</package>""")
        zf.writestr("OEBPS/Images/cover.jpg", cover)
        zf.writestr("OEBPS/Text/c1.xhtml", """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>第一章</h1><p>正文。</p></body></html>""")

    assert extract_epub_cover_bytes(str(p)) == cover
    cached = extract_epub_cover_file(str(p), str(tmp_path / "cache"))
    assert cached and Path(cached).read_bytes() == cover
    assert parse_external_epub(str(p)).cover_bytes == cover


def test_dialog_initial_cover_shows_hero_and_preview(tmp_path: Path) -> None:
    """传 initial_cover_path 后，头图卡与封面分组都直接显示原书封面。"""
    from PySide6.QtGui import QPixmap

    from gui.download_dialog import DownloadDialog

    cover = tmp_path / "original.png"
    cover.write_bytes(_png())

    dlg = DownloadDialog(
        {"title": "原封面书", "source": "gui_rule"},
        fmt="epub", fixed_fmt="epub", allow_cover=True,
        initial_cover_path=str(cover),
    )
    try:
        assert isinstance(dlg._hero_cover.pixmap(), QPixmap)
        assert not dlg._hero_cover.pixmap().isNull(), "头图卡未显示原书封面"
        assert dlg._hero_cover.text() == ""
        assert not dlg.cover_preview.pixmap().isNull(), "封面展示页未显示原书封面"
        assert dlg.cover_path_edit.text() == str(cover)
        assert dlg.btn_cover_upscale.isEnabled()
        assert dlg.options()["cover_path"] == str(cover)
    finally:
        dlg.close()
        dlg.deleteLater()


def test_gui_rule_page_passes_original_cover_to_dialog(
    tmp_path: Path,
        messy_epub: Path, monkeypatch) -> None:
    """独立页打开规则设置时，把轻量提取出的原书封面交给对话框。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QListWidgetItem

    from gui.datastore import DataStore
    from gui.views import gui_rule_view as grv
    from gui.views.gui_rule_view import GuiRuleView

    captured = {}

    class FakeDialog:
        def __init__(self, book, **kwargs):
            captured["book"] = book
            captured["kwargs"] = kwargs

        def options(self):
            return {}

        def exec(self):
            return QDialog.Rejected

        def close(self):
            pass

        def deleteLater(self):
            pass

    class FakeMainWindow:
        def __init__(self):
            # 隔离：不能读写真实 ~/.qimao_gui/，避免用户本地设置污染断言
            self.store = DataStore(str(tmp_path / 'store'))
            self.queue_view = None
            self.tabs = None

    # open_options 内部是函数级 import，替换真正的模块属性即可
    import gui.download_dialog as dd
    monkeypatch.setattr(dd, "DownloadDialog", FakeDialog)

    view = GuiRuleView(FakeMainWindow())
    try:
        view._paths = [str(messy_epub)]
        item = QListWidgetItem()
        item.setData(Qt.UserRole, str(messy_epub))
        view.file_list.addItem(item)
        item.setSelected(True)
        view.open_options()
        initial = captured["kwargs"].get("initial_cover_path", "")
        assert initial and Path(initial).is_file()
        assert Path(initial).read_bytes().startswith(b"\x89PNG")
    finally:
        view.close()
        view.deleteLater()


def test_gui_rule_options_are_per_book(messy_epub: Path, tmp_path: Path,
                                       monkeypatch) -> None:
    """规则设置和加入队列都只作用于选中书：逐本处理，不批量入队。"""
    import shutil

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDialog, QLabel

    from gui.datastore import DataStore
    from gui.i18n import tr
    from gui.views import gui_rule_view as grv
    from gui.views.gui_rule_view import GuiRuleView

    second = tmp_path / "第二本.epub"
    shutil.copyfile(messy_epub, second)

    class FakeQueue:
        def __init__(self):
            self.tasks = []

        def add_task(self, book, save_path, fmt, options=None):
            self.tasks.append((book, save_path, fmt, options or {}))

    class FakeTabs:
        def setCurrentWidget(self, widget):
            pass

    class FakeMainWindow:
        def __init__(self):
            # 隔离：不能读写真实 ~/.qimao_gui/，避免用户本地设置污染断言
            self.store = DataStore(str(tmp_path / 'store'))
            self.queue_view = FakeQueue()
            self.tabs = FakeTabs()

        def resolve_save_dir(self, source=""):
            return "/tmp/gui_rule_out"

    captured = {}

    class FakeDialog:
        instances = []

        def __init__(self, book, **kwargs):
            self.book = book
            self.kwargs = kwargs
            FakeDialog.instances.append(self)
            captured["book"] = book
            captured["kwargs"] = kwargs

        def options(self):
            # 只有真实书会打开对话框；默认配置已从设置直接组装，不再走探针。
            return {"marker": "selected", "chapter_font": "builtin:test"}

        def exec(self):
            return QDialog.Accepted if self.book.get("title") else QDialog.Rejected

        def close(self):
            pass

        def deleteLater(self):
            pass

    import gui.download_dialog as dd
    monkeypatch.setattr(dd, "DownloadDialog", FakeDialog)
    monkeypatch.setattr(grv.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(
        grv._fd, "open_files",
        lambda *a, **k: [str(messy_epub), str(second)])

    mw = FakeMainWindow()
    view = GuiRuleView(mw)
    try:
        view.add_epubs()
        assert len(view._paths) == 2

        # 没选中书时，规则设置和加入队列都不应该动作。
        view.file_list.clearSelection()
        before = len(FakeDialog.instances)
        tasks_before = len(mw.queue_view.tasks)
        view.open_options()
        assert len(FakeDialog.instances) == before, "未选中书时不应打开规则设置"
        view.start_rebuild()
        assert len(mw.queue_view.tasks) == tasks_before, "未选中书时不应入队"

        second_item = view.file_list.item(1)
        assert str(second_item.data(Qt.UserRole)) == str(second)
        second_item.setSelected(True)
        view.open_options()

        assert captured["book"]["title"] == second.stem
        assert captured["kwargs"].get("initial_cover_path")
        assert view._options_by_path[str(second)]["marker"] == "selected"
        assert str(messy_epub) not in view._options_by_path

        row = view.file_list.itemWidget(second_item)
        name = row.findChild(QLabel, "grName")
        assert tr("gui_rule.configured") in name.text()

        # 当前只选中第二本：只允许第二本入队，第一本必须留在列表里。
        view.start_rebuild()
        tasks = mw.queue_view.tasks
        assert len(tasks) == 1
        assert tasks[0][3]["gui_rule_path"] == str(second)
        assert tasks[0][3]["marker"] == "selected"
        assert str(second) not in view._options_by_path, "已入队书的临时配置应清掉"
        assert str(messy_epub) in view._paths, "未选中的书不应被入队或移除"

        # 再选第一本，仍按单本入队；这次用全局默认规则。
        view.file_list.item(0).setSelected(True)
        view.start_rebuild()
        assert len(mw.queue_view.tasks) == 2
        assert mw.queue_view.tasks[1][3]["gui_rule_path"] == str(messy_epub)
        # 没单独设置的书用全局默认：不含 marker，字体是设置里的默认值。
        assert "marker" not in mw.queue_view.tasks[1][3]
        assert mw.queue_view.tasks[1][3]["chapter_font"] == "builtin:mashan"
    finally:
        view.close()
        view.deleteLater()
