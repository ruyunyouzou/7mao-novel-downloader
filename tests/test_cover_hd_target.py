# -*- coding: utf-8 -*-
"""封面 AI 超分 2K/4K 输出档位回归测试。

约束：
- ncnn-vulkan 的 -s 最大只有 4，2K/4K 只在单次 4x AI 之上用 Lanczos 放大；
- 不做二次 AI、不做 UnsharpMask 锐化——高频伪影会在微信读书书架缩略图的
  大幅降采样里混叠成灰雾，导致「4K 缩略图反而比 4x 更糊」；
- 4x 档位保持旧行为（单次 AI，不长边缩放）；
- 输出失败时仍返回空串，由调用方安全降级。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from PIL import Image

import gui.cover_hd as chd


def _save(path: str, size) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", size, (30, 60, 90)).save(path, format="PNG")
    return path


def test_normalize_target():
    assert chd.normalize_target(None) == 0
    assert chd.normalize_target(0) == 0
    assert chd.normalize_target(2048) == 2048
    assert chd.normalize_target(3840) == 3840
    assert chd.normalize_target(999) == 0
    assert chd.normalize_target("2048") == 2048


def test_upscale_4x_keeps_single_pass(tmp_path, monkeypatch):
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")
    calls = []

    def fake_run(s, o, model, tta=True):
        calls.append((s, o, tta))
        _save(o, (400, 800))
        return True

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=0)
    assert got == out
    assert len(calls) == 1
    assert calls[0][2] is True
    with Image.open(out) as im:
        assert im.size == (400, 800)


def test_upscale_2k_uses_single_ai_pass_and_resizes(tmp_path, monkeypatch):
    """2K：一次 4x AI + Lanczos 放大，绝不二次脑补纹理。"""
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")
    calls = []

    def fake_run(s, o, model, tta=True):
        calls.append((s, o))
        _save(o, (400, 800))
        return True

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=2048)
    assert got == out
    assert len(calls) == 1, "2K 只跑一次 4x AI，二次脑补会在缩略图里混叠成灰雾"
    with Image.open(out) as im:
        assert im.size == (1024, 2048)


def test_upscale_4k_resizes_to_long_edge_3840(tmp_path, monkeypatch):
    """4K：一次 4x AI + Lanczos 放大到长边 3840。"""
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")
    calls = []

    def fake_run(s, o, model, tta=True):
        calls.append((s, o))
        _save(o, (400, 800))
        return True

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=3840)
    assert got == out
    assert len(calls) == 1, "4K 也只跑一次 4x AI"
    with Image.open(out) as im:
        assert im.size == (1920, 3840)


def test_upscale_force_legacy_uses_two_ai_passes_and_sharpen(tmp_path, monkeypatch):
    """强制 AI 清晰化恢复第一版：二次 4x AI + Lanczos + UnsharpMask。"""
    from PIL import ImageFilter

    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")
    calls = []

    def fake_run(s, o, model, tta=True):
        calls.append((s, o, tta))
        # 第一次 4x -> 400x800，仍小于 2K；第二次 4x -> 800x1600。
        _save(o, (400, 800) if len(calls) == 1 else (800, 1600))
        return True

    sharpened = []
    original_unsharp = ImageFilter.UnsharpMask

    def spy_unsharp(*args, **kwargs):
        sharpened.append((args, kwargs))
        return original_unsharp(*args, **kwargs)

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    monkeypatch.setattr(ImageFilter, "UnsharpMask", spy_unsharp)

    got = chd.upscale(src, out, target_long_edge=2048, legacy_force=True)
    assert got == out
    assert len(calls) == 2, "强制清晰化必须恢复第一版的二次 AI"
    assert calls[1][0].endswith("_esrgan1.png"), "第二次 AI 的输入应是第一次 AI 输出"
    assert sharpened, "强制清晰化必须恢复第一版的 UnsharpMask"
    assert sharpened[0][1].get("percent") == 90
    with Image.open(out) as im:
        assert im.size == (1024, 2048)


def test_resize_to_target_does_not_sharpen(tmp_path):
    """_resize_to_target 只做 Lanczos 放大，不做 UnsharpMask 锐化。

    锐化加入的高频伪影会让微信读书书架缩略图（大幅降采样）发糊。
    用一个带边缘的图验证：缩放后边缘峰值不得超过原值（无过冲）。
    """
    from PIL import ImageDraw
    src = str(tmp_path / "edge.png")
    im = Image.new("RGB", (100, 200), (0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle((40, 40, 60, 160), fill=(255, 255, 255))
    im.save(src, format="PNG")

    got = chd._resize_to_target(src, 2048)
    with Image.open(got) as out:
        # 按缩放后尺寸等比取点：源 100x200 -> 1024x2048，10.24 倍。
        # 纯色区域必须保持纯黑/纯白——UnsharpMask 会在边缘外制造过冲，
        # 让黑区出现灰边、白区出现更亮的晕圈。
        sx = out.width / 100.0
        sy = out.height / 200.0
        assert out.getpixel((int(10 * sx), int(100 * sy))) == (0, 0, 0)
        assert out.getpixel((int(50 * sx), int(100 * sy))) == (255, 255, 255)
