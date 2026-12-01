# -*- coding: utf-8 -*-
"""哔哩轻小说分卷导出（单独适配版）回归测试。

用户要求：哔哩下载选项与文库8一样，并要求做「单独适配版」分卷导出——
整本 / 按卷分文件 / 仅所选卷三种模式，正文只抓一次，每卷文件名带卷名与章节范围。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


# ------------------------------------------------------------------ UI 面板

def test_bili_dialog_has_volume_panel(qapp):
    """哔哩弹窗有分卷面板，且标题标明哔哩（与文库8同构）。"""
    import gui.download_dialog as dd
    from PySide6.QtWidgets import QGroupBox, QRadioButton

    d = dd.DownloadDialog({"source": "bilinovel", "id": "2388", "title": "测试书"})
    try:
        assert d._volume_group is not None
        assert "哔哩" in d._volume_group.title()
        radios = [r.text() for r in d._volume_group.findChildren(QRadioButton)]
        assert any("整本" in x for x in radios)
        assert any("按卷" in x for x in radios)
        assert any("所选卷" in x for x in radios)
    finally:
        d.close()


def test_other_source_has_no_volume_panel(qapp):
    """番茄/七猫弹窗不应出现分卷面板（保证零回归）。"""
    import gui.download_dialog as dd

    for src in ("fanqie", "qimao"):
        d = dd.DownloadDialog({"source": src, "id": "1", "title": "测试书"})
        try:
            assert d._volume_group is None
        finally:
            d.close()


def test_bili_options_include_volume_mode(qapp):
    """分卷模式下 options() 写入 volume_mode / selected_volumes。"""
    import gui.download_dialog as dd
    from gui.wenku8_core.wenku8_volumes import (
        MODE_WHOLE, MODE_PER_VOLUME, MODE_SELECTED,
    )

    d = dd.DownloadDialog({"source": "bilinovel", "id": "2388", "title": "测试书"})
    try:
        assert d._volume_group is not None
        # 默认整本
        assert d.options()["volume_mode"] == MODE_WHOLE
        # 按卷分文件
        d._vol_radio_per.setChecked(True)
        assert d.options()["volume_mode"] == MODE_PER_VOLUME
        # 仅所选卷
        d._vol_radio_selected.setChecked(True)
        opts = d.options()
        assert opts["volume_mode"] == MODE_SELECTED
        assert isinstance(opts["selected_volumes"], list)
    finally:
        d.close()


def test_bili_catalog_worker_exists():
    """哔哩目录 worker 存在且与文库8 worker 相互独立。"""
    import gui.download_dialog as dd
    assert hasattr(dd, "_BiliCatalogWorker")
    assert hasattr(dd, "_Wenku8CatalogWorker")
    assert dd._BiliCatalogWorker is not dd._Wenku8CatalogWorker


# ------------------------------------------------------------------ 插件导出

def _fake_catalog():
    return [
        {"index": 0, "title": "第1章", "url": "https://x/c1", "vol": "第一卷"},
        {"index": 1, "title": "第2章", "url": "https://x/c2", "vol": "第一卷"},
        {"index": 2, "title": "第3章", "url": "https://x/c3", "vol": "第二卷"},
    ]


def test_bili_plugin_volume_dispatch(tmp_path, monkeypatch):
    """volume_mode=per_volume 时分派到 _download_volumes，不走整本下载。"""
    import plugins.bilinovel_downloader_plugin as bp

    called = {}

    class FakeDownloader(bp.BiliNovelDownloader):
        def _download_volumes(self, *a, **kw):
            called["yes"] = True
            return bp.DownloadResult(book_id="1", title="T", success=True)

    monkeypatch.setattr(bp, "BiliBookSource", lambda: None)
    dl = FakeDownloader()
    dl.download("1", str(tmp_path), fmt="epub", volume_mode="per_volume")
    assert called.get("yes") is True


def test_bili_plugin_volume_export_no_network_repeat(tmp_path, monkeypatch):
    """分卷导出：正文只 prefetch 一次，每卷各调一次 build_txt 且带卷名文件名。"""
    import plugins.bilinovel_downloader_plugin as bp

    calls = {"prefetch": 0, "build": []}

    class FakeSource:
        def __init__(self):
            self.closed = False

        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            calls["prefetch"] += 1
            if on_progress:
                on_progress(3, 3)
            return (
                {"title": "测试书", "author": "作者"},
                _fake_catalog(),
                ["正文1", "正文2", "正文3"],
            )

        def cover_bytes(self, book_id, session):
            return b"\xff\xd8\xffORIGINAL"

        def close(self):
            self.closed = True

    def fake_build(**kw):
        calls["build"].append(kw)
        return {"file_path": f"f{len(calls['build'])}.epub",
                "chapters": kw["end_chapter"] - kw["start_chapter"] + 1,
                "title": kw.get("title_hint", "测试书"), "author": ""}

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    monkeypatch.setattr("gui.qimao_core.build_txt", fake_build, raising=False)

    dl = bp.BiliNovelDownloader()
    result = dl.download("1", str(tmp_path), fmt="epub", title="测试书",
                         volume_mode="per_volume")
    assert result.success is True
    assert calls["prefetch"] == 1  # 正文只预取一次
    assert len(calls["build"]) == 2  # 两卷各 build 一次
    # 每卷文件名模板带卷名与章节范围
    assert "第一卷" in calls["build"][0]["filename_template"]
    assert "第二卷" in calls["build"][1]["filename_template"]
    # 每卷用站点原图（不逐卷抓插图、不做 AI 超分）
    assert calls["build"][0]["cover_bytes"] == b"\xff\xd8\xffORIGINAL"
    # 产物收进书名子目录
    assert result.extra["output_dir"].endswith("测试书")
    assert len(result.extra["volumes"]) == 2


def test_bili_plugin_volume_selected(tmp_path, monkeypatch):
    """仅所选卷模式只导出勾选的那一卷。"""
    import plugins.bilinovel_downloader_plugin as bp

    built = []

    class FakeSource:
        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            return ({"title": "测试书"}, _fake_catalog(), ["a", "b", "c"])

        def cover_bytes(self, book_id, session):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    monkeypatch.setattr(
        "gui.qimao_core.build_txt",
        lambda **kw: (built.append(kw),
                      {"file_path": "f.epub", "chapters": 2,
                       "title": "测试书", "author": ""})[1],
        raising=False)

    dl = bp.BiliNovelDownloader()
    result = dl.download("1", str(tmp_path), fmt="epub", title="测试书",
                         volume_mode="selected", selected_volumes=["第二卷"])
    assert result.success is True
    assert len(built) == 1
    assert "第二卷" in built[0]["filename_template"]


def test_bili_plugin_volume_no_selection_fails(tmp_path, monkeypatch):
    """仅所选卷模式但未勾选任何卷 → 失败并给出中文提示。"""
    import plugins.bilinovel_downloader_plugin as bp

    class FakeSource:
        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            return ({"title": "测试书"}, _fake_catalog(), ["a", "b", "c"])

        def cover_bytes(self, book_id, session):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(bp, "BiliBookSource", FakeSource)
    dl = bp.BiliNovelDownloader()
    result = dl.download("1", str(tmp_path), fmt="epub", title="测试书",
                         volume_mode="selected", selected_volumes=[])
    assert result.success is False
    assert "未选择任何卷" in result.message


def _run_volume_export_with_source(tmp_path, monkeypatch, fake_source_cls,
                                   hd_path=""):
    """辅助：跑一次按卷导出，返回每次 build 的 cover_bytes 列表。"""
    import plugins.bilinovel_downloader_plugin as bp

    built = []

    def fake_build(**kw):
        built.append(kw)
        return {"file_path": f"f{len(built)}.epub", "chapters": 1,
                "title": "测试书", "author": ""}

    monkeypatch.setattr(bp, "BiliBookSource", fake_source_cls)
    monkeypatch.setattr("gui.qimao_core.build_txt", fake_build, raising=False)

    dl = bp.BiliNovelDownloader()
    result = dl.download("1", str(tmp_path), fmt="epub", title="测试书",
                         volume_mode="per_volume", hd_cover_path=hd_path)
    assert result.success is True
    assert built, "应有 build 调用"
    return [kw["cover_bytes"] for kw in built]


def test_volume_cover_prefers_each_volume_cover(tmp_path, monkeypatch):
    """每卷封面首选目录页该卷的日版封面，优先于 AI 超分和整本原图。"""
    import plugins.bilinovel_downloader_plugin as bp

    hd_file = tmp_path / "hd.jpg"
    hd_file.write_bytes(b"\xff\xd8\xffAI_HD_IMAGE")

    class FakeSource:
        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            return ({"title": "测试书"}, _fake_catalog(), ["a", "b", "c"])

        def volume_cover_bytes(self, vol_name):
            return b"\xff\xd8\xff" + vol_name.encode()  # 每卷不同封面

        def cover_bytes(self, book_id, session):
            return b"\xff\xd8\xffORIGINAL"

        def close(self):
            pass

    covers = _run_volume_export_with_source(tmp_path, monkeypatch, FakeSource,
                                            hd_path=str(hd_file))
    # 首选每卷封面，不是超分图也不是整本原图
    assert all(b"AI_HD_IMAGE" not in c and b"ORIGINAL" not in c for c in covers)
    # 不同卷拿到不同封面（按卷名区分），证明逐卷取而非全书共用一张
    assert len(set(covers)) > 1, "不同卷应有各自封面"


def test_volume_cover_falls_back_to_ai_hd(tmp_path, monkeypatch):
    """该卷封面拿不到时，才用 AI 超分兜底。"""
    import plugins.bilinovel_downloader_plugin as bp

    hd_file = tmp_path / "hd.jpg"
    hd_file.write_bytes(b"\xff\xd8\xffAI_HD_IMAGE")

    class FakeSource:
        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            return ({"title": "测试书"}, _fake_catalog(), ["a", "b", "c"])

        def volume_cover_bytes(self, vol_name):
            return b""  # 该卷封面拿不到

        def cover_bytes(self, book_id, session):
            return b"\xff\xd8\xffORIGINAL"

        def close(self):
            pass

    covers = _run_volume_export_with_source(tmp_path, monkeypatch, FakeSource,
                                            hd_path=str(hd_file))
    assert all(c == b"\xff\xd8\xffAI_HD_IMAGE" for c in covers)


def test_volume_cover_falls_back_to_original(tmp_path, monkeypatch):
    """卷封面和 AI 超分都不可用时，退回整本原图。"""
    import plugins.bilinovel_downloader_plugin as bp

    class FakeSource:
        def _session(self):
            return None

        def prefetch_book(self, book_id, session, on_progress=None):
            return ({"title": "测试书"}, _fake_catalog(), ["a", "b", "c"])

        def volume_cover_bytes(self, vol_name):
            return b""

        def cover_bytes(self, book_id, session):
            return b"\xff\xd8\xffORIGINAL"

        def close(self):
            pass

    covers = _run_volume_export_with_source(tmp_path, monkeypatch, FakeSource)
    assert all(c == b"\xff\xd8\xffORIGINAL" for c in covers)
