"""哔哩正文与图片流水线重叠的回归测试。

背景：旧实现等**全部正文**抓完才启动图片预取，插图多的书总耗时是两段相加。
现在每抓完一章就把该章插图提交给共享图片池，与后续正文抓取并行，总耗时
接近 max(正文, 图片) 而非两者之和。

收尾仍会调用 ``_prefetch_images``：它开头跳过已缓存 URL，幂等，只补漏——
所以「增量漏图」不会让插图缺失。

这里锁定两条契约：
1. 图片下载在正文抓取**尚未结束**时就已经开始（真重叠，而非事后批量）；
2. 收尾补漏仍生效，最终图片齐全。
"""

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.bili_core.source import BiliBookSource  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _make_source(monkeypatch, chapters, img_delay=0.25, text_delay=0.02):
    """构造一个源：正文抓取快、图片下载慢，便于观察重叠。"""
    src = BiliBookSource(use_browser_fallback=False)
    events = []
    lock = threading.Lock()
    text_started = threading.Event()
    all_text_done = threading.Event()

    def fake_chapter_text(ctx, chapter, session, report):
        with lock:
            events.append(("text_start", chapter["i"]))
        text_started.set()
        time.sleep(text_delay)
        # 每章带两张图
        return (f"正文{chapter['i']}"
                f"[[WENKU8IMG:https://img.example/{chapter['i']}-a.png]]"
                f"[[WENKU8IMG:https://img.example/{chapter['i']}-b.png]]")

    def fake_fetch_one_image(url, attempts, delays):
        with lock:
            events.append(("img_start", url))
        time.sleep(img_delay)
        with src._lock:
            src._image_cache[url] = PNG
        with lock:
            events.append(("img_done", url))

    monkeypatch.setattr(src, "chapter_text", fake_chapter_text)
    monkeypatch.setattr(src, "_fetch_one_image", fake_fetch_one_image)
    monkeypatch.setattr(src, "_repair_broken_chapters",
                        lambda *a, **k: None)
    monkeypatch.setattr(src, "_worker_session", lambda base: None)

    catalog = [{"i": i, "url": f"https://www.bilinovel.net/novel/1/{i}.html",
                "title": f"第{i}章"} for i in range(chapters)]
    return src, catalog, events, text_started, all_text_done


def test_images_start_before_all_text_done(monkeypatch):
    """图片下载必须在正文全部抓完之前就已启动（真重叠）。

    章节数需超过正文并发上限（_TEXT_WORKERS=8），否则 8 并发会一次性把所有
    章节提交完，图片启动时正文已全部发出——那样测不出重叠。真实场景是几十
    上百章、每章有网络往返，这里用 24 章 + 逐章耗时模拟。
    """
    chapters = 24
    src, catalog, events, _started, _done = _make_source(
        monkeypatch, chapters, img_delay=0.3, text_delay=0.05)

    src.prefetch_texts(None, catalog, None, None)

    with_lock = list(events)
    text_starts = [e for e in with_lock if e[0] == "text_start"]
    img_starts = [e for e in with_lock if e[0] == "img_start"]

    assert len(text_starts) == chapters
    assert img_starts, "必须有图片下载"

    # 最后一次正文开始抓取时，已经有图片下载启动过 → 说明重叠发生
    last_text_idx = max(i for i, e in enumerate(with_lock)
                        if e[0] == "text_start")
    img_before_last_text = [e for e in with_lock[:last_text_idx]
                            if e[0] == "img_start"]
    assert img_before_last_text, (
        "图片下载应与正文抓取重叠：最后一张正文开始前就该有图片在下载")


def test_all_images_cached_at_end(monkeypatch):
    """收尾补漏生效：返回时全部插图都已进缓存。"""
    chapters = 5
    src, catalog, _events, _s, _d = _make_source(
        monkeypatch, chapters, img_delay=0.01, text_delay=0.0)

    texts = src.prefetch_texts(None, catalog, None, None)

    wanted = src.image_urls_in(texts)
    assert len(wanted) == chapters * 2
    missing = [u for u in wanted if not src._image_cache.get(u)]
    assert not missing, f"收尾补漏应保证图片齐全，缺: {missing}"


def test_no_duplicate_image_download(monkeypatch):
    """同一张图只提交一次（跨章重复 URL 不重复下载）。"""
    src = BiliBookSource(use_browser_fallback=False)
    calls = []
    lock = threading.Lock()

    shared = "https://img.example/shared.png"

    def fake_chapter_text(ctx, chapter, session, report):
        return f"正文[[WENKU8IMG:{shared}]]"

    def fake_fetch_one_image(url, attempts, delays):
        with lock:
            calls.append(url)
        with src._lock:
            src._image_cache[url] = PNG

    monkeypatch.setattr(src, "chapter_text", fake_chapter_text)
    monkeypatch.setattr(src, "_fetch_one_image", fake_fetch_one_image)
    monkeypatch.setattr(src, "_repair_broken_chapters", lambda *a, **k: None)
    monkeypatch.setattr(src, "_worker_session", lambda base: None)

    catalog = [{"i": i, "url": f"https://www.bilinovel.net/novel/1/{i}.html",
                "title": f"第{i}章"} for i in range(4)]
    src.prefetch_texts(None, catalog, None, None)

    # 增量阶段去重后只提交一次；收尾 _prefetch_images 跳过已缓存 → 不重复
    assert len(calls) == 1, f"重复 URL 不应重复下载，实际下载 {len(calls)} 次"
