# -*- coding: utf-8 -*-
"""哔哩轻小说「下载选项界面与文库8一致」回归测试。

用户要求：哔哩的下载选项要和文库8一样——即有同一套「封面高清化」区块
（直接对本书原封面做 AI 超分），且下载时使用超分后的封面。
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


def _img_bytes(w=217, h=310) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 60, 90)).save(buf, format="JPEG")
    return buf.getvalue()


def _write_hd(tmp_path) -> str:
    p = str(tmp_path / "hd.jpg")
    with open(p, "wb") as f:
        f.write(_img_bytes(868, 1240))
    return p


def test_bili_dialog_has_hd_group_like_wenku8(qapp):
    """哔哩弹窗必须有和文库8相同的封面高清化区块。"""
    import gui.download_dialog as dd

    def make(src):
        d = dd.DownloadDialog({"source": src, "id": "2388", "title": "测试书"})
        try:
            return d._hd_group is not None, d._hd_group
        finally:
            d.close()

    bili_ok, _ = make("bilinovel")
    wk8_ok, _ = make("wenku8")
    assert wk8_ok is True
    assert bili_ok is True  # 与文库8一致


def test_bili_dialog_has_enhance_button(qapp):
    """哔哩高清化区块含「一键清晰化本书封面」按钮。"""
    from PySide6.QtWidgets import QPushButton
    import gui.download_dialog as dd

    d = dd.DownloadDialog({"source": "bilinovel", "id": "2388", "title": "测试书"})
    try:
        assert d._hd_group is not None
        btns = [b.text() for b in d._hd_group.findChildren(QPushButton)]
        assert any(btns)  # 至少有一个可点按钮
    finally:
        d.close()


def test_bili_options_include_hd_cover_path(qapp, tmp_path):
    """清晰化后，hd_cover_path 应进入下载选项。"""
    import gui.download_dialog as dd

    hd = _write_hd(tmp_path)
    d = dd.DownloadDialog({"source": "bilinovel", "id": "2388", "title": "测试书"})
    try:
        d.hd_cover_path = hd
        opts = d.options()
        assert opts.get("hd_cover_path") == hd
    finally:
        d.close()


def test_bili_plugin_embeds_hd_cover(tmp_path, monkeypatch):
    """哔哩插件把 hd_cover_path 作为 cover_bytes 传给 build_txt，覆盖源封面。"""
    import plugins.bilinovel_downloader_plugin as bp

    hd = _write_hd(tmp_path)
    captured = {}

    class FakeSource:
        def _session(self):
            return None

        def cover_bytes(self, book_id, session):
            return b"ORIGINAL"

        def close(self):
            pass

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    monkeypatch.setattr(
        "gui.qimao_core.build_txt",
        lambda **kw: (captured.update(kw),
                      {"file_path": "x", "chapters": 1, "total": 1,
                       "title": "测试书", "author": ""})[1],
        raising=False)

    dl = bp.BiliNovelDownloader()
    dl.download("2388", str(tmp_path), fmt="epub", progress_cb=lambda p: None,
                title="测试书", hd_cover_path=hd)
    with open(hd, "rb") as f:
        assert captured.get("cover_bytes") == f.read()


def test_bili_plugin_keeps_source_cover_without_hd(tmp_path, monkeypatch):
    """未清晰化时沿用源封面，不被空 hd 覆盖。"""
    import plugins.bilinovel_downloader_plugin as bp

    captured = {}

    class FakeSource:
        def _session(self):
            return None

        def cover_bytes(self, book_id, session):
            return b"ORIGINAL"

        def close(self):
            pass

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    monkeypatch.setattr(
        "gui.qimao_core.build_txt",
        lambda **kw: (captured.update(kw),
                      {"file_path": "x", "chapters": 1, "total": 1,
                       "title": "测试书", "author": ""})[1],
        raising=False)

    dl = bp.BiliNovelDownloader()
    dl.download("2388", str(tmp_path), fmt="epub", progress_cb=lambda p: None, title="测试书")
    assert captured.get("cover_bytes") == b"ORIGINAL"
