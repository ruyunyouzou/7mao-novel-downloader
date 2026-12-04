# -*- coding: utf-8 -*-
"""番茄 / 七猫「封面 AI 清晰化」回归测试。

约束（来自用户明确要求）：
- 番茄：清晰化的对象必须是**用户自己导入的那张图**，不去联网另找图；
- 七猫：**直接用本书原封面**超分，不需要用户导入任何图片；
- 两者失败都必须安全降级为原图/默认封面，绝不阻断下载。
"""
import io
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def _img_bytes(w=217, h=310, color=(30, 60, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return buf.getvalue()


def _write(tmp_path, name="cover.jpg", w=217, h=310) -> str:
    p = str(tmp_path / name)
    with open(p, "wb") as f:
        f.write(_img_bytes(w, h))
    return p


def test_fanqie_group_has_enhance_button(qapp, tmp_path):
    """番茄弹窗必须有「AI 清晰化这张图」按钮，且未导入图时禁用。"""
    from PySide6.QtWidgets import QPushButton
    import gui.download_dialog as dd
    from gui.fanqie_core.meta_override import remove_override

    book = {"source": "fanqie", "id": "999111", "title": "测试番茄书"}
    remove_override("999111")
    dlg = dd.DownloadDialog(book)
    try:
        assert getattr(dlg, "fanqie_hd_btn", None) is not None
        assert dlg.fanqie_hd_btn.text()
        assert not dlg.fanqie_hd_btn.isEnabled()   # 没导入图 -> 不可点
        assert dlg.findChildren(QPushButton)
    finally:
        dlg.close()


def test_fanqie_enhance_uses_imported_image(qapp, tmp_path, monkeypatch):
    """番茄：清晰化只作用于用户导入的那张图，不联网另找。"""
    import gui.download_dialog as dd
    import gui.cover_hd as chd
    from gui.fanqie_core.meta_override import remove_override

    src = _write(tmp_path, "imported.jpg")
    big = _write(tmp_path, "imported_hd.png", 868, 1240)

    monkeypatch.setattr(chd, "is_hd_image", lambda p: os.path.abspath(p) == os.path.abspath(big))
    monkeypatch.setattr(chd, "supported", lambda: True)
    called = {}

    def fake_upscale(path, out_path="", **kw):
        called["src"] = path
        return big

    monkeypatch.setattr(chd, "upscale", fake_upscale)
    # 断言不会去联网取本书封面
    monkeypatch.setattr(chd, "book_cover_bytes",
                        lambda b: pytest.fail("番茄不应联网另取封面"))

    book = {"source": "fanqie", "id": "999222", "title": "测试番茄书"}
    remove_override("999222")
    dlg = dd.DownloadDialog(book)
    try:
        dlg.official_cover_path = src
        worker = dd._UserCoverEnhanceWorker(src)
        box = {}
        worker.done.connect(lambda p, m: box.update(path=p, msg=m))
        worker.run()
        assert called["src"] == src, "清晰化的不是导入的那张图"
        assert box.get("path") == big
    finally:
        dlg.close()


def test_user_worker_keeps_original_when_unsupported(qapp, tmp_path, monkeypatch):
    """不支持超分时返回原图路径，保证封面仍可用。"""
    import gui.download_dialog as dd
    import gui.cover_hd as chd
    src = _write(tmp_path)
    monkeypatch.setattr(chd, "is_hd_image", lambda p: False)
    monkeypatch.setattr(chd, "supported", lambda: False)
    w = dd._UserCoverEnhanceWorker(src)
    box = {}
    w.done.connect(lambda p, m: box.update(path=p, msg=m))
    w.run()
    assert box["path"] == src
    assert "不支持" in box["msg"] or "原图" in box["msg"]


def test_qimao_group_uses_book_cover_no_import(qapp, tmp_path, monkeypatch):
    """七猫：弹窗只有「一键清晰化本书封面」，不需要导入图片。"""
    import gui.download_dialog as dd
    import gui.cover_hd as chd

    src = _write(tmp_path, "book.jpg")
    big = _write(tmp_path, "book_hd.png", 868, 1240)
    monkeypatch.setattr(chd, "is_hd_image", lambda p: os.path.abspath(p) == os.path.abspath(big))
    monkeypatch.setattr(chd, "supported", lambda: True)
    monkeypatch.setattr(chd, "book_cover_bytes", lambda b: _img_bytes())
    monkeypatch.setattr(chd, "save_bytes_as_cover", lambda d, h="": src)
    monkeypatch.setattr(chd, "upscale", lambda p, out_path="", **kw: big)

    book = {"source": "qimao", "id": "888", "title": "测试七猫书"}
    dlg = dd.DownloadDialog(book)
    try:
        assert getattr(dlg, "_qimao_hd_group", None) is not None
        # 七猫分组不应出现任何「导入自己的图片」按钮
        hint_texts = [b.text() for b in dlg._qimao_hd_group.findChildren(
            type(dlg.qimao_hd_preview).__mro__[1]) if hasattr(b, "text")]
        from PySide6.QtWidgets import QPushButton
        btns = [b.text() for b in dlg._qimao_hd_group.findChildren(QPushButton)]
        assert not any("导入" in t for t in btns), f"七猫不应要求导入图片: {btns}"

        worker = dd._BookCoverFetchEnhanceWorker(book)
        box = {}
        worker.done.connect(lambda p, m: box.update(path=p, msg=m))
        worker.run()
        assert box.get("path") == big, "七猫未使用本书封面超分结果"
    finally:
        dlg.close()


def test_qimao_options_pass_hd_cover_path(qapp, tmp_path):
    """七猫选了清晰化封面后，options() 要把它传给内核。"""
    import gui.download_dialog as dd
    hd = _write(tmp_path, "hd.jpg", 868, 1240)
    book = {"source": "qimao", "id": "888", "title": "测试七猫书"}
    dlg = dd.DownloadDialog(book)
    try:
        dlg.qimao_hd_path = hd
        assert dlg.options().get("hd_cover_path") == hd
        dlg.qimao_hd_path = ""
        assert "hd_cover_path" not in dlg.options()
    finally:
        dlg.close()


def test_qimao_plugin_embeds_hd_cover(tmp_path, monkeypatch):
    """七猫插件要把 hd_cover_path 作为 cover_bytes 传给 build_txt。"""
    import plugins.qimao_downloader_plugin as qp

    hd = _write(tmp_path, "hd.jpg", 868, 1240)
    captured = {}

    def fake_build_txt(**kw):
        captured.update(kw)
        return {"file_path": str(tmp_path / "out.epub"), "chapters": 1,
                "total": 1, "total_chapters": 1, "start_chapter": 1, "end_chapter": 1,
                "title": "测试七猫书", "author": ""}

    monkeypatch.setattr(qp, "build_txt", fake_build_txt, raising=False)
    dl = qp.QimaoRealDownloader()
    dl.download("888", str(tmp_path), fmt="epub", progress_cb=lambda p: None,
                title="测试七猫书", hd_cover_path=hd)
    with open(hd, "rb") as f:
        expect = f.read()
    assert captured.get("cover_bytes") == expect


def test_qimao_plugin_ignores_missing_hd_file(tmp_path, monkeypatch):
    """hd_cover_path 指向不存在文件时，cover_bytes 必须为空而不是报错。"""
    import plugins.qimao_downloader_plugin as qp
    captured = {}
    monkeypatch.setattr(qp, "build_txt",
                        lambda **kw: (captured.update(kw),
                                      {"file_path": "x", "chapters": 0,
                                       "total": 0, "total_chapters": 0, "start_chapter": 1, "end_chapter": 0,
                                       "title": "t", "author": ""})[1], raising=False)
    dl = qp.QimaoRealDownloader()
    dl.download("888", str(tmp_path), fmt="epub", progress_cb=lambda p: None,
                title="t", hd_cover_path=str(tmp_path / "not_exist.png"))
    assert captured.get("cover_bytes") == b""


def test_qimao_group_shows_when_source_missing(qapp, monkeypatch):
    """真实路径回归：搜索/详情入库的七猫书 source 可能为空，弹窗仍须显示 AI 超分分组。

    截图《我和软萌女友的恋爱日常》即因此缺失分组——旧代码用严格
    ``source == "qimao"`` 判断，空 source 匹配不上，分组根本不创建。
    修复：数据层补齐 source，入口再把空值规范化为 qimao。
    """
    import gui.download_dialog as dd

    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)
    book = {"id": "888", "title": "我和软萌女友的恋爱日常"}  # 无 source，即搜索结果原样
    dlg = dd.DownloadDialog(book)
    try:
        assert book.get("source") == "qimao", "空 source 应被规范化为 qimao"
        assert getattr(dlg, "_qimao_hd_group", None) is not None, \
            "七猫书即使缺 source 也必须显示封面 AI 超分分组"
        assert getattr(dlg, "_hd_group", None) is None, "不应误显示文库8分组"
        assert getattr(dlg, "fanqie_hd_btn", None) is None, "不应误显示番茄按钮"
    finally:
        dlg.close()


def test_qimao_source_kept_for_other_sources(qapp, monkeypatch):
    """兜底只针对空 source：番茄/文库8的显式 source 不能被改写成 qimao。"""
    import gui.download_dialog as dd

    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)
    for src, expect_qimao in (("fanqie", False), ("wenku8", False), ("qimao", True)):
        book = {"source": src, "id": "1", "title": "t"}
        dlg = dd.DownloadDialog(book)
        try:
            assert book["source"] == src, f"{src} 不应被兜底改写"
            assert (getattr(dlg, "_qimao_hd_group", None) is not None) == expect_qimao
        finally:
            dlg.close()


def test_qimao_search_and_detail_carry_source(monkeypatch):
    """数据层：七猫搜索结果与详情结果都必须带 source='qimao'。

    这是本次 bug 的源头——两处返回都缺 source，导致下游弹窗把七猫书
    当「未知书源」，分组与徽章都不显示。
    """
    import gui.api as api

    class _Resp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    # 搜索：接口返回一本 show_type=0 的真实书
    search_data = {"data": {"books": [{
        "id": "888", "original_title": "我和软萌女友的恋爱日常",
        "original_author": "某作者", "show_type": "0", "image_link": "http://x/c.jpg",
    }]}}
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: _Resp(search_data))
    results = api.search_books("软萌女友")
    assert results and results[0].get("source") == "qimao"

    # 详情：接口返回 book.title
    detail_data = {"data": {"book": {
        "title": "我和软萌女友的恋爱日常", "author": "某作者",
        "intro": "简介", "image_link": "http://x/c.jpg",
    }}}
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: _Resp(detail_data))
    info = api.get_book_info("888")
    assert info.get("source") == "qimao"


def test_fanqie_done_not_overwritten_by_progress100(qapp, tmp_path, monkeypatch):
    """番茄：done 之后再发 progress(100) 不能把「已完成」改回「正在…100%」。"""
    from PySide6.QtCore import QThread, Signal
    import gui.download_dialog as dd
    import gui.cover_hd as chd

    cover = _write(tmp_path, "fanqie_cover.jpg")
    monkeypatch.setattr(chd, "supported", lambda: True)
    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)

    class _FakeWorker(QThread):
        done = Signal(str, str)
        progress = Signal(int)
        status = Signal(str)

        def __init__(self, *args, **kwargs):
            super().__init__()

        def run(self):
            # 模拟真实顺序：进度推进 -> 完成 -> finally 补发 100%
            self.progress.emit(50)
            self.status.emit("正在 AI 清晰化导入的图片…")
            self.done.emit(cover, "已清晰化，将用作本次封面")
            self.progress.emit(100)

    monkeypatch.setattr(dd, "_UserCoverEnhanceWorker", _FakeWorker)
    book = {"source": "fanqie", "id": "777777", "title": "测试番茄书"}
    dlg = dd.DownloadDialog(book)
    try:
        dlg.official_cover_path = cover
        dlg._fanqie_upscale_imported()
        worker = dlg._fanqie_hd_worker
        worker.wait(2000)
        qapp.processEvents()
        text = dlg.fanqie_hd_status.text()
        assert "100%" not in text, f"完成文案被 100% 进度覆盖: {text}"
        assert "已清晰化" in text, f"未显示完成文案: {text}"
    finally:
        dlg.close()


def test_qimao_done_not_overwritten_by_progress100(qapp, tmp_path, monkeypatch):
    """七猫：done 之后再发 progress(100) 不能把「已完成」改回「正在…」。"""
    from PySide6.QtCore import QThread, Signal
    import gui.download_dialog as dd
    import gui.cover_hd as chd

    cover = _write(tmp_path, "qimao_cover.jpg")
    monkeypatch.setattr(chd, "supported", lambda: True)
    monkeypatch.setattr(chd, "book_cover_bytes", lambda b: _img_bytes())
    monkeypatch.setattr(chd, "save_bytes_as_cover", lambda d, h="": cover)
    monkeypatch.setattr(chd, "is_hd_image", lambda p: False)
    monkeypatch.setattr(chd, "upscale", lambda p, out_path="", **kw: cover)
    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)

    class _FakeWorker(QThread):
        done = Signal(str, str)
        progress = Signal(int)
        status = Signal(str)

        def __init__(self, *args, **kwargs):
            super().__init__()

        def run(self):
            self.progress.emit(60)
            self.done.emit(cover, "本书封面已清晰化，将用作本次 EPUB 封面")
            self.progress.emit(100)

    monkeypatch.setattr(dd, "_BookCoverFetchEnhanceWorker", _FakeWorker)
    book = {"source": "qimao", "id": "888", "title": "测试七猫书"}
    dlg = dd.DownloadDialog(book)
    try:
        dlg._qimao_hd_enhance_book()
        worker = dlg._qimao_hd_worker
        worker.wait(2000)
        qapp.processEvents()
        text = dlg.qimao_hd_status.text()
        assert "100%" not in text, f"完成文案被 100% 进度覆盖: {text}"
        assert "已清晰化" in text, f"未显示完成文案: {text}"
    finally:
        dlg.close()


def test_hd_target_combo_exists(qapp, monkeypatch):
    """所有封面高清化分组都要有 4x / 2K / 4K 输出档位和独立强制按钮。"""
    import gui.download_dialog as dd
    from PySide6.QtWidgets import QPushButton

    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)
    for source, attr, force_attr in (
        ("wenku8", "hd_target_combo", "hd_force_btn"),
        ("fanqie", "fanqie_hd_target_combo", "fanqie_hd_force_btn"),
        ("qimao", "qimao_hd_target_combo", "qimao_hd_force_btn"),
    ):
        dlg = dd.DownloadDialog({"source": source, "id": "1", "title": "测试"})
        try:
            combo = getattr(dlg, attr, None)
            assert combo is not None, f"{source} 缺少输出档位下拉框"
            assert {combo.itemData(i) for i in range(combo.count())} == {
                0, 2048, 3840}
            force = getattr(dlg, force_attr, None)
            assert force is not None, f"{source} 缺少强制清晰化按钮"
            assert isinstance(force, QPushButton), \
                f"{source} 强制清晰化应为独立按钮而非勾选框"
        finally:
            dlg.close()


def test_worker_passes_target_to_upscale(qapp, tmp_path, monkeypatch):
    """清晰化 worker 必须把用户选的 2K/4K 档位传给超分后端。"""
    import gui.download_dialog as dd
    import gui.cover_hd as chd

    src = _write(tmp_path)
    big = _write(tmp_path, "imported_hd.png", 1024, 2048)
    monkeypatch.setattr(chd, "is_hd_image", lambda p: False)
    monkeypatch.setattr(chd, "supported", lambda: True)
    called = {}

    def fake_upscale(path, out_path="", **kw):
        called.update(kw)
        return big

    monkeypatch.setattr(chd, "upscale", fake_upscale)
    worker = dd._UserCoverEnhanceWorker(src, target_long_edge=2048)
    box = {}
    worker.done.connect(lambda p, m: box.update(path=p, msg=m))
    worker.run()
    assert box.get("path") == big
    assert called.get("target_long_edge") == 2048


def test_force_upscale_overrides_hd_skip(qapp, tmp_path, monkeypatch):
    """官方大图尺寸达标时，点强制清晰化按钮仍必须走 AI 超分。"""
    import gui.download_dialog as dd
    import gui.cover_hd as chd

    src = _write(tmp_path, "official.jpg", 600, 860)
    big = _write(tmp_path, "official_hd.png", 2400, 3440)
    monkeypatch.setattr(chd, "is_hd_image", lambda p: True)
    monkeypatch.setattr(chd, "supported", lambda: True)
    called = {"n": 0}

    def fake_upscale(path, out_path="", **kw):
        called["n"] += 1
        called["force"] = kw.get("force")
        called["legacy_force"] = kw.get("legacy_force")
        return big

    monkeypatch.setattr(chd, "upscale", fake_upscale)

    # 不强制：默认跳过，仍返回原图
    w1 = dd._BookCoverEnhanceWorker({"id": "1"}, src)
    box1 = {}
    w1.done.connect(lambda p, m: box1.update(path=p, msg=m))
    w1.run()
    assert box1.get("path") == src
    assert "默认跳过" in box1.get("msg", "")
    assert called["n"] == 0

    # 强制：即使 is_hd_image 为真也跑超分
    w2 = dd._BookCoverEnhanceWorker({"id": "1"}, src, force=True)
    box2 = {}
    w2.done.connect(lambda p, m: box2.update(path=p, msg=m))
    w2.run()
    assert box2.get("path") == big
    assert called["n"] == 1
    assert called["legacy_force"] is True, "强制清晰化必须走第一版 AI 算法"


def test_force_buttons_trigger_force_true(qapp, monkeypatch):
    """各书源的独立强制清晰化按钮点击后，必须以 force=True 触发对应处理函数。"""
    import gui.download_dialog as dd

    monkeypatch.setattr(dd.DownloadDialog, "_start_hero_cover",
                        lambda self, *a, **k: None, raising=False)
    # (书源, 按钮属性, 被触发的方法名, 构造参数)
    cases = (
        ("wenku8", "hd_force_btn", "_hd_enhance_current", {}),
        ("bilinovel", "hd_force_btn", "_hd_enhance_current", {}),
        ("fanqie", "fanqie_hd_force_btn", "_fanqie_upscale_imported", {}),
        ("qimao", "qimao_hd_force_btn", "_qimao_hd_enhance_book", {}),
        ("gui_rule", "gui_rule_hd_force_btn", "_gui_rule_upscale_cover",
         {"allow_cover": True}),
    )
    for source, btn_attr, method, kwargs in cases:
        dlg = dd.DownloadDialog(
            {"source": source, "id": "1", "title": "测试"}, **kwargs)
        calls = {}
        monkeypatch.setattr(
            dlg, method,
            lambda force=False, _m=method, **k: calls.__setitem__(_m, force))
        try:
            getattr(dlg, btn_attr).click()
            assert calls.get(method) is True, \
                f"{source} 点强制按钮未以 force=True 触发 {method}"
        finally:
            dlg.close()
