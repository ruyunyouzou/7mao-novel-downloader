"""哔哩图片预取链路的性能回归测试。

背景（两处已修复的性能缺陷）：

1. ``_fetch_one_image`` 每次重试都新建 ``requests.Session``，每张图都付一次
   TCP+TLS 握手。文库8图床实测握手占掉近一半耗时（复用 7.1s vs 新建 14.0s）。
   修复：改为线程本地 Session 复用（``_image_session``）。
2. 图片并发硬编码 3，而图片域名（img.bilinovel.com）与主站不同域、预取阶段
   本就不走 ``_img_limiter``，并发度可以独立提高。

这里锁定「同线程复用 / 跨线程隔离 / 并发度取常量」三条契约。
"""

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.bili_core import source as src_mod  # noqa: E402
from gui.bili_core.source import BiliBookSource  # noqa: E402


def _fresh_source() -> BiliBookSource:
    """每个用例独立源实例，避免图片 Session 池跨用例串味。"""
    src_mod._IMAGE_TLS = threading.local()
    return BiliBookSource(use_browser_fallback=False)


def test_image_session_reused_within_thread():
    """同一线程多次取图片 Session 必须复用同一对象（省掉握手）。"""
    src = _fresh_source()
    first = src._image_session()
    assert src._image_session() is first


def test_image_session_isolated_across_threads():
    """不同线程拿到独立 Session（requests.Session 非线程安全）。"""
    src = _fresh_source()
    got = {}

    def work(i):
        got[i] = src._image_session()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(v) for v in got.values()}) == 4


def test_image_session_separate_from_worker_session():
    """图片池与正文池分开：不同域名，连接池不互抢带宽。"""
    src = _fresh_source()
    img = src._image_session()
    worker = src._worker_session(src._session())
    assert img is not worker


def test_fetch_one_image_reuses_session_across_attempts(monkeypatch):
    """一张图多次重试只建一个 Session（修复前每次 attempt 新建）。"""
    src = _fresh_source()
    created = []

    class _Resp:
        def __init__(self, content):
            self.content = content

    class _S:
        def __init__(self):
            created.append(1)
            self.headers = {}

        def get(self, url, timeout=None):
            # 前两次给错误页，第三次给真图 → 走满 3 次 attempt
            if len(created) >= 1 and getattr(self, "_n", 0) >= 2:
                return _Resp(b"\xff\xd8\xffOK")
            self._n = getattr(self, "_n", 0) + 1
            return _Resp(b"<html>403</html>")

    monkeypatch.setattr(src, "_session", lambda: _S())
    src._fetch_one_image("https://img.example/a.jpg", attempts=3, delays=())

    assert len(created) == 1, "多次重试必须复用同一 Session"


def test_image_workers_constant_used(monkeypatch):
    """图片并发度取 _IMG_WORKERS 常量，不再硬编码 3。"""
    src = _fresh_source()
    urls = [f"https://img.example/{i}.jpg" for i in range(40)]
    texts = ["".join(f"[[WENKU8IMG:{u}]]" for u in urls)]

    seen_concurrency = []

    class _Resp:
        def __init__(self):
            self.content = b"\xff\xd8\xffOK"

    class _S:
        def __init__(self):
            self.headers = {}

        def get(self, url, timeout=None):
            return _Resp()

    monkeypatch.setattr(src, "_session", lambda: _S())

    import concurrent.futures as cf
    orig = cf.ThreadPoolExecutor

    class _SpyPool(orig):
        def __init__(self, max_workers=None, **kw):
            seen_concurrency.append(max_workers)
            super().__init__(max_workers=max_workers, **kw)

    monkeypatch.setattr(cf, "ThreadPoolExecutor", _SpyPool)
    src._prefetch_images(texts)

    assert seen_concurrency, "应当创建线程池"
    assert max(seen_concurrency) == min(src_mod._IMG_WORKERS, len(urls))
    assert src_mod._IMG_WORKERS > 3, "图片并发应已从硬编码 3 提高"
