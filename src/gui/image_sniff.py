"""图片字节魔数校验（统一实现）。

背景：这个判定此前在 8 个文件里各写了一遍，规则还不一致——

- JPEG：有的判 ``\\xff\\xd8``（SOI），有的判 ``\\xff\\xd8\\xff``（SOI + 首个标记）
- WebP：有的要求 ``RIFF....WEBP`` 双条件，有的**只判** ``data[8:12] == b"WEBP"``，
  后者会把任意 ≥12 字节的数据误判成图片（拦截页、JSON 片段都可能命中）
- BMP：只有 ``cover_helper`` 认
- 拦截页：只有部分实现会先拒绝 403/404 返回的 HTML

本模块给出唯一权威实现，调用方按需选择是否启用「拒绝 HTML 拦截页」。

设计契约：所有函数对空输入返回 False/空串，绝不抛异常。
"""

from __future__ import annotations

# 常见图片魔数（按判定顺序排列，命中即返回）
_JPEG_SOI = b"\xff\xd8"
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_GIF_SIGS = (b"GIF87a", b"GIF89a")
_BMP_SIG = b"BM"
_RIFF = b"RIFF"
_WEBP = b"WEBP"

# 403/404/风控页特征（不区分大小写匹配）
_BLOCK_MARKERS = (
    b"<html",
    b"<!doctype",
    b"<h1>welcome</h1>",
    b"attention required",
    b"just a moment",
    b"cf-error",
)


def _is_webp(data: bytes) -> bool:
    """WebP 必须同时满足 RIFF 容器与 WEBP 标识，缺一不可。"""
    return len(data) >= 12 and data[:4] == _RIFF and data[8:12] == _WEBP


def is_image_bytes(data: bytes, reject_html: bool = False) -> bool:
    """判断字节串是否为真实图片（jpg/png/gif/webp/bmp）。

    :param data: 待校验的字节串
    :param reject_html: 是否先拒绝明显是 HTML/风控拦截页的响应体
    """
    if not data:
        return False
    if reject_html:
        head = data[:512].lower()
        if any(marker in head for marker in _BLOCK_MARKERS):
            return False
    return (
        data.startswith(_JPEG_SOI)
        or data.startswith(_PNG_SIG)
        or data[:6] in _GIF_SIGS
        or _is_webp(data)
        or data.startswith(_BMP_SIG)
    )


def image_ext(data: bytes) -> str:
    """按魔数推断图片扩展名（含点），无法识别时返回空串。"""
    if not data:
        return ""
    if data.startswith(_JPEG_SOI):
        return ".jpg"
    if data.startswith(_PNG_SIG):
        return ".png"
    if data[:6] in _GIF_SIGS:
        return ".gif"
    if _is_webp(data):
        return ".webp"
    if data.startswith(_BMP_SIG):
        return ".bmp"
    return ""
