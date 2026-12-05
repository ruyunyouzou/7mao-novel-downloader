"""图片魔数校验共享模块的回归测试。

背景：该判定此前在 8 个文件各写一遍且规则不一致，其中两处 WebP 只判
``data[8:12] == b"WEBP"`` 而不校验 RIFF 容器，会把任意 ≥12 字节的数据
（如拦截页、JSON 片段）误判成图片。收敛到 ``gui.image_sniff`` 后在此锁定。
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.image_sniff import image_ext, is_image_bytes  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
GIF87 = b"GIF87a" + b"\x00" * 32
GIF89 = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 16
BMP = b"BM" + b"\x00" * 32


@pytest.mark.parametrize("data", [JPEG, PNG, GIF87, GIF89, WEBP, BMP])
def test_accepts_real_formats(data):
    assert is_image_bytes(data)


@pytest.mark.parametrize("data", [b"", None, b"<html>404</html>", b"{}"])
def test_rejects_non_image(data):
    assert not is_image_bytes(data)


def test_webp_requires_riff_container():
    """只带 WEBP 标识但没有 RIFF 容器的不算图片（旧实现的误判点）。"""
    assert not is_image_bytes(b"XXXXXXXXWEBP")
    assert not is_image_bytes(b"<html>....WEBP")
    assert is_image_bytes(WEBP)


def test_reject_html_option():
    """reject_html=True 时额外拒绝风控/错误页，即使它开头看着像图片。"""
    blocked = b"<html><h1>Welcome</h1></html>"
    assert not is_image_bytes(blocked)
    assert not is_image_bytes(blocked, reject_html=True)
    # 真图片不受 reject_html 影响
    assert is_image_bytes(JPEG, reject_html=True)


def test_image_ext():
    assert image_ext(JPEG) == ".jpg"
    assert image_ext(PNG) == ".png"
    assert image_ext(GIF89) == ".gif"
    assert image_ext(WEBP) == ".webp"
    assert image_ext(BMP) == ".bmp"
    assert image_ext(b"") == ""
    assert image_ext(b"not-an-image") == ""


def test_never_raises_on_short_input():
    """短于魔数长度的输入不能抛异常（切片越界是常见坑）。"""
    for n in range(0, 13):
        assert not is_image_bytes(b"\x00" * n)
