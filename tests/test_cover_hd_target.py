# -*- coding: utf-8 -*-
"""封面 AI 超分 2K/4K 输出档位回归测试。

约束：
- ncnn-vulkan 的 -s 最大只有 4，2K/4K 必须在 4x AI 之上再做二次 4x + 缩放；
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


def test_upscale_2k_uses_two_ai_passes_and_resizes(tmp_path, monkeypatch):
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")
    calls = []

    def fake_run(s, o, model, tta=True):
        calls.append((s, o))
        _save(o, (400, 800) if os.path.basename(s).startswith("src") else (1600, 3200))
        return True

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=2048)
    assert got == out
    assert len(calls) == 2, "4x 结果长边 800 < 2048，必须再跑一次 4x"
    with Image.open(out) as im:
        assert im.size == (1024, 2048)


def test_upscale_4k_resizes_to_long_edge_3840(tmp_path, monkeypatch):
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")

    def fake_run(s, o, model, tta=True):
        _save(o, (400, 800) if os.path.basename(s).startswith("src") else (1600, 3200))
        return True

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=3840)
    assert got == out
    with Image.open(out) as im:
        assert im.size == (1920, 3840)


def test_upscale_second_pass_failure_falls_back_to_first(tmp_path, monkeypatch):
    """二次 AI 失败时退回第一次 4x 并缩放到目标，不让整次清晰化失败。"""
    src = _save(str(tmp_path / "src.jpg"), (100, 200))
    out = str(tmp_path / "out.png")

    def fake_run(s, o, model, tta=True):
        if os.path.basename(s).startswith("src"):
            _save(o, (400, 800))
            return True
        return False

    monkeypatch.setattr(chd, "ensure_tool", lambda cb=None: True)
    monkeypatch.setattr(chd, "_run_esrgan", fake_run)
    got = chd.upscale(src, out, target_long_edge=2048)
    assert got == out
    with Image.open(out) as im:
        assert max(im.size) == 2048, "二次失败时仍应基于第一次 4x 缩放到 2K"
