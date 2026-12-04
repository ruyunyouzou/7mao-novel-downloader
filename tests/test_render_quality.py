# -*- coding: utf-8 -*-
"""渲染质量回归：抗锯齿路径统一 + 高 DPI 位图标记。

高分屏下发虚的根因是按逻辑像素画出的 QPixmap 没有标记 devicePixelRatio，
Qt 会把它当设备像素再放大一次。这里验证封面 / 占位图 / 图标都按当前 DPR
生成并标记。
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
    return QApplication.instance() or QApplication([])


def test_hidpi_helpers_follow_device_scale(qapp, monkeypatch):
    from gui import render_quality as rq
    from PySide6.QtGui import QPixmap

    monkeypatch.setattr(rq, "device_scale", lambda: 1.0)
    assert rq.hidpi_pixels(60, 80) == (60, 80)

    monkeypatch.setattr(rq, "device_scale", lambda: 2.0)
    assert rq.hidpi_pixels(60, 80) == (120, 160)
    pm = rq.mark_hidpi(QPixmap(120, 160))
    assert pm.devicePixelRatio() == 2.0


def test_fallback_cover_hidpi_and_cache(qapp, monkeypatch):
    from gui import render_quality as rq
    from gui.cover_helper import fallback_pixmap, _cached_fallback

    _cached_fallback.cache_clear()
    monkeypatch.setattr(rq, "device_scale", lambda: 2.0)
    pm2 = fallback_pixmap("高分屏封面", 60, 80)
    assert (pm2.width(), pm2.height()) == (120, 160)
    assert pm2.devicePixelRatio() == 2.0
    # 同一 DPR 命中缓存
    assert fallback_pixmap("高分屏封面", 60, 80) is pm2

    monkeypatch.setattr(rq, "device_scale", lambda: 1.0)
    pm1 = fallback_pixmap("高分屏封面", 60, 80)
    assert pm1 is not pm2  # 不同 DPR 不能复用旧位图
    assert (pm1.width(), pm1.height()) == (60, 80)
    assert pm1.devicePixelRatio() == 1.0


def test_scaled_cover_hidpi(qapp, monkeypatch):
    from gui import render_quality as rq
    from gui.cover_helper import scaled_pixmap
    from PySide6.QtGui import QImage

    monkeypatch.setattr(rq, "device_scale", lambda: 2.0)
    img = QImage(600, 800, QImage.Format_RGB32)  # 3:4，与目标 60×80 同比例
    img.fill("#336699")
    pm = scaled_pixmap(img, 60, 80)
    assert (pm.width(), pm.height()) == (120, 160)
    assert pm.devicePixelRatio() == 2.0


def test_smooth_transform_marks_dpr(qapp, monkeypatch):
    from gui import render_quality as rq
    from PySide6.QtGui import QPixmap

    monkeypatch.setattr(rq, "device_scale", lambda: 2.0)
    src = QPixmap(256, 256)
    out = rq.smooth_transform(src, 32)
    assert (out.width(), out.height()) == (64, 64)
    assert out.devicePixelRatio() == 2.0


def test_antialias_toggle_reaches_all_painters(qapp, monkeypatch):
    """抗锯齿开关必须同时控制三个 render hint，且绘制路径都走统一入口。"""
    from gui import render_quality as rq
    from PySide6.QtGui import QPainter, QImage

    img = QImage(40, 40, QImage.Format_RGB32)
    p = QPainter(img)

    monkeypatch.setattr(rq, "enabled", lambda: True)
    rq.apply_painter(p, text=True, smooth=True)
    assert p.testRenderHint(QPainter.Antialiasing)
    assert p.testRenderHint(QPainter.TextAntialiasing)
    assert p.testRenderHint(QPainter.SmoothPixmapTransform)

    monkeypatch.setattr(rq, "enabled", lambda: False)
    rq.apply_painter(p, text=True, smooth=True)
    assert not p.testRenderHint(QPainter.Antialiasing)
    assert not p.testRenderHint(QPainter.TextAntialiasing)
    assert not p.testRenderHint(QPainter.SmoothPixmapTransform)
    p.end()
