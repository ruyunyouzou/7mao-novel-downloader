# -*- coding: utf-8 -*-
"""文库8分卷导出「兜底封面」改为 AI 超分图的回归测试。

背景：分卷导出时每卷优先用该卷插图页的竖图。整卷插图都抓不到时，旧逻辑
回退详情页那张 217×310 压缩小图（糊）。现改为回退「AI 超分后的清晰大图」，
并按书缓存（38 卷只超分一次）。任何不可用情况都必须安全降级为 b""，
由 build_txt 继续回退原小图——绝不因为清晰化失败而出不了书。
"""
import io
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image

import gui.cover_hd as cover_hd
import plugins.wenku8_downloader_plugin as plugin
import gui.wenku8_core.wenku8_official_cover as official


def _jpeg_bytes(w=217, h=310, color=(30, 60, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def temp_cache(tmp_path, monkeypatch):
    """把超分兜底缓存目录指到临时目录，避免污染用户目录。"""
    d = tmp_path / "hd_covers"
    monkeypatch.setattr(plugin, "_HD_FALLBACK_DIR", str(d))
    return d


def test_fallback_prefers_official_cover_when_cached(temp_cache, monkeypatch):
    """官方大图已缓存时直接用，不做超分（清晰图优先于超分图）。"""
    calls = []
    monkeypatch.setattr(official, "cached_official_cover",
                        lambda aid: b"\xff\xd8\xffOFFICIAL")
    monkeypatch.setattr(cover_hd, "upscale",
                        lambda *a, **k: calls.append(1) or "")
    assert plugin._ai_hd_cover_fallback("123") == b"\xff\xd8\xffOFFICIAL"
    assert not calls


def test_fallback_upscales_small_cover_and_caches(temp_cache, monkeypatch):
    """没有官方大图时，把详情页小图超分成清晰图，并落盘缓存。"""
    monkeypatch.setattr(official, "cached_official_cover", lambda aid: b"")
    monkeypatch.setattr(cover_hd, "supported", lambda: True)

    def fake_save(data, hint=""):
        p = os.path.join(str(temp_cache.parent), "src.jpg")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def fake_upscale(src, out_path="", **kw):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\nHD_RESULT" + b"0" * 2048)
        return out_path

    monkeypatch.setattr(cover_hd, "save_bytes_as_cover", fake_save)
    monkeypatch.setattr(cover_hd, "upscale", fake_upscale)

    import gui.wenku8_core.wenku8_app_api as app_api
    monkeypatch.setattr(app_api, "fetch_cover_data", lambda aid: _jpeg_bytes())

    out = plugin._ai_hd_cover_fallback("2580")
    assert out.startswith(b"\x89PNG\r\n\x1a\nHD_RESULT")
    # 结果已缓存：第二次直接读缓存，不再调 upscale
    n = {"upscale": 0}
    monkeypatch.setattr(cover_hd, "upscale",
                        lambda *a, **k: n.__setitem__("upscale", n["upscale"] + 1) or "")
    again = plugin._ai_hd_cover_fallback("2580")
    assert again.startswith(b"\x89PNG\r\n\x1a\nHD_RESULT")
    assert n["upscale"] == 0


def test_fallback_degrades_to_empty_when_unsupported(temp_cache, monkeypatch):
    """系统不支持超分时返回 b""，交给 build_txt 回退原小图。"""
    monkeypatch.setattr(official, "cached_official_cover", lambda aid: b"")
    monkeypatch.setattr(cover_hd, "supported", lambda: False)
    assert plugin._ai_hd_cover_fallback("2580") == b""


def test_fallback_degrades_when_upscale_fails(temp_cache, monkeypatch):
    """超分跑失败（无 Vulkan/进程异常）也安全降级为 b""。"""
    monkeypatch.setattr(official, "cached_official_cover", lambda aid: b"")
    monkeypatch.setattr(cover_hd, "supported", lambda: True)
    monkeypatch.setattr(cover_hd, "save_bytes_as_cover",
                        lambda d, h="": os.path.join(str(temp_cache.parent), "s.jpg"))
    monkeypatch.setattr(cover_hd, "upscale", lambda *a, **k: "")
    import gui.wenku8_core.wenku8_app_api as app_api
    monkeypatch.setattr(app_api, "fetch_cover_data", lambda aid: _jpeg_bytes())
    assert plugin._ai_hd_cover_fallback("2580") == b""


def test_fallback_handles_empty_book_id(temp_cache):
    assert plugin._ai_hd_cover_fallback("") == b""


def test_volume_cover_falls_back_to_hd_when_no_illustration(temp_cache, monkeypatch):
    """整卷没有插图时，volume_cover 返回超分图而不是 b''。"""
    from plugins.wenku8_downloader_plugin import Wenku8BookSource
    monkeypatch.setattr(plugin, "_ai_hd_cover_fallback",
                        lambda bid: b"\xff\xd8\xffHD" if bid == "2580" else b"")
    src = Wenku8BookSource()
    vols = [{"index": 0, "is_illustration": False}]
    texts = ["<div>正文无图</div>"]
    assert src.volume_cover(vols, texts, book_id="2580") == b"\xff\xd8\xffHD"
