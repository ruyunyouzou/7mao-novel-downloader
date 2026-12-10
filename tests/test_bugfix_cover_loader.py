# -*- coding: utf-8 -*-
"""回归：封面加载的两个真实缺陷。

1. CoverLoader 的 App API 通道失败时无条件 return，把 cover_url 兜底跳过了；
2. 换一批时卡片被复用，旧 loader 已投递的 queued 信号会把新书封面盖成旧书。
"""
import io
import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _jpeg_bytes() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (20, 30), "red").save(buf, "JPEG")
    return buf.getvalue()


def test_app_api_failure_falls_back_to_cover_url(qapp, monkeypatch):
    import gui.wenku8_core.wenku8_app_api as app_api
    import gui.cover_helper as helper
    from gui import book_card

    monkeypatch.setattr(app_api, "fetch_cover_data", lambda aid: b"")
    # 签名要与实现一致：CoverLoader 现在会显式传 timeout（默认 6 秒）
    monkeypatch.setattr(helper, "fetch_cover_smart",
                        lambda url, title="", timeout=10: _jpeg_bytes())

    loader = book_card.CoverLoader("https://example.com/cover.jpg", app_aid="123")
    got = []
    loader.loaded.connect(lambda url, img: got.append((url, img)))
    try:
        loader.run()  # 同步执行线程体，避免依赖事件循环
    finally:
        book_card._orphan_loaders.discard(loader)

    assert len(got) == 1
    assert got[0][0] == "https://example.com/cover.jpg"
    assert not got[0][1].isNull()


class _FakeLoader(QObject):
    loaded = Signal(str, QImage)

    def isRunning(self):
        return False

    def requestInterruption(self):
        pass

    def wait(self, ms):
        return True


def test_stale_loader_result_is_ignored(qapp):
    from gui.book_card import BookCard

    card = BookCard({"title": "新书", "cover": ""})
    current = _FakeLoader()
    stale = _FakeLoader()
    card._loader = current
    stale.loaded.connect(card._on_cover)

    img = QImage(20, 30, QImage.Format_RGB32)
    img.fill("#ff0000")
    stale.loaded.emit("old-url", img)

    assert card._cover_img is None  # 旧 loader 的迟到图不能落到新书上
    card.deleteLater()
