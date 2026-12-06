"""哔哩失效章节修补并发化的回归测试。

背景：旧实现对每个 ``_broken`` 占位章**串行**做「抓相邻章 HTML → 解析导航 →
重抓正文」，N 个失效章 = 2N 次串行网络往返，失效章多的书拖尾明显。

现在：先把相邻章 HTML 批量并发预抓（索引去重），再并发重抓正文；results /
catalog 的回写留在主线程串行执行，避免并发写共享结构。

这里锁定四条契约：
1. 多失效章的相邻页抓取**真并发**（串行耗时会远超并发耗时）；
2. 连续失效章共享同一邻居时只抓一次（nav 索引去重）；
3. 已缓存正文的失效章不触发任何修补请求；
4. 修补成功后 catalog 摘掉 ``_broken``、results 写回正文，且并发下不串味。
"""

import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from gui.bili_core.source import BiliBookSource  # noqa: E402


def _nav_html(broken_url: str) -> str:
    """构造一个「上一页/下一页」导航，指向指定真 URL。"""
    return (f"var ReadParams={{url_previous:'{broken_url}',"
            f"url_next:'{broken_url}'}};")


def _catalog(n_broken: int):
    """生成 [正常, 失效, 正常, 失效, ...] 交替目录。"""
    cat = []
    for k in range(n_broken):
        base = 170500 + k * 10
        cat.append({"id": str(base), "title": f"正常{k}", "index": len(cat) + 1,
                    "url": f"https://www.bilinovel.net/novel/3361/{base}.html",
                    "vol": "卷1"})
        cat.append({"id": "javascript:;", "title": f"失效{k}", "index": len(cat) + 1,
                    "url": "", "vol": "卷1", "_broken": True})
    # 末尾补一个正常章，供最后一个失效章反向探测
    cat.append({"id": "179999", "title": "尾章", "index": len(cat) + 1,
                "url": "https://www.bilinovel.net/novel/3361/179999.html",
                "vol": "卷1"})
    return cat


def test_nav_prefetch_is_concurrent(monkeypatch):
    """相邻页抓取必须并发：8 个失效章串行需 ~1.6s，并发应远低于此。"""
    src = BiliBookSource(use_browser_fallback=False)
    catalog = _catalog(8)

    inflight = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def fake_get_page_html(session, url, *a, **k):
        with lock:
            inflight["now"] += 1
            inflight["peak"] = max(inflight["peak"], inflight["now"])
        try:
            time.sleep(0.2)
            # 每个正常章的「下一页」都指向紧随其后的失效章真 URL
            idx = int(url.rsplit("/", 1)[-1].split(".")[0])
            return _nav_html(f"/novel/3361/{idx + 1}.html")
        finally:
            with lock:
                inflight["now"] -= 1

    monkeypatch.setattr(src, "_get_page_html", fake_get_page_html)
    monkeypatch.setattr(
        src, "chapter_text",
        lambda ctx, ch, session, report: "补回正文" if ch.get("url") else "")

    results = {}
    t0 = time.time()
    src._repair_broken_chapters(None, catalog, None, results)
    elapsed = time.time() - t0

    assert inflight["peak"] > 1, "相邻页抓取应并发，实际峰值并发为 1（退化为串行）"
    assert elapsed < 1.0, f"并发后耗时 {elapsed:.2f}s 接近串行水平，疑似未生效"
    assert len(results) == 8, f"8 个失效章都应补回正文，实际 {len(results)}"


def test_nav_index_dedup_shared_neighbors(monkeypatch):
    """连续失效章共享同一邻居时，相邻页只抓一次。"""
    src = BiliBookSource(use_browser_fallback=False)
    # 目录：[正常, 失效, 失效, 失效, 正常] —— 三个失效章共享 0 与 4 两个邻居
    catalog = [
        {"id": "1", "title": "章0", "index": 1,
         "url": "https://www.bilinovel.net/novel/3361/100.html", "vol": "卷1"},
        {"id": "javascript:;", "title": "失效A", "index": 2,
         "url": "", "vol": "卷1", "_broken": True},
        {"id": "javascript:;", "title": "失效B", "index": 3,
         "url": "", "vol": "卷1", "_broken": True},
        {"id": "javascript:;", "title": "失效C", "index": 4,
         "url": "", "vol": "卷1", "_broken": True},
        {"id": "2", "title": "章4", "index": 5,
         "url": "https://www.bilinovel.net/novel/3361/104.html", "vol": "卷1"},
    ]
    calls = []

    def fake_get_page_html(session, url, *a, **k):
        calls.append(url)
        if url.endswith("100.html"):
            return _nav_html("/novel/3361/101.html")  # 正向可解 A
        return "var ReadParams={url_previous:'/novel/3361/103.html',url_next:''};"

    monkeypatch.setattr(src, "_get_page_html", fake_get_page_html)
    monkeypatch.setattr(
        src, "chapter_text",
        lambda ctx, ch, session, report: "正文" if ch.get("url") else "")

    src._repair_broken_chapters(None, catalog, None, {})
    assert sorted(calls) == [
        "https://www.bilinovel.net/novel/3361/100.html",
        "https://www.bilinovel.net/novel/3361/104.html",
    ], f"共享邻居只应各抓一次，实际 {calls}"


def test_cached_broken_chapter_triggers_no_request(monkeypatch):
    """已有正文的失效章（缓存命中）不触发任何修补请求。"""
    src = BiliBookSource(use_browser_fallback=False)
    catalog = _catalog(2)
    calls = []

    monkeypatch.setattr(
        src, "_get_page_html",
        lambda session, url, *a, **k: calls.append(url) or "")
    monkeypatch.setattr(
        src, "chapter_text",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重抓")))

    results = {i: "已缓存" for i, ch in enumerate(catalog) if ch.get("_broken")}
    src._repair_broken_chapters(None, catalog, None, results)
    assert calls == [], f"缓存命中时不应发任何请求，实际 {calls}"


def test_repair_results_do_not_cross_contaminate(monkeypatch):
    """并发修补后，每个失效章拿到的正文必须对应自己的真 URL。"""
    src = BiliBookSource(use_browser_fallback=False)
    catalog = _catalog(6)
    # 修补会摘掉 _broken，先记下原本失效的索引
    broken_idx = [i for i, ch in enumerate(catalog) if ch.get("_broken")]
    assert len(broken_idx) == 6

    def fake_get_page_html(session, url, *a, **k):
        idx = int(url.rsplit("/", 1)[-1].split(".")[0])
        return _nav_html(f"/novel/3361/{idx + 1}.html")

    monkeypatch.setattr(src, "_get_page_html", fake_get_page_html)
    monkeypatch.setattr(
        src, "chapter_text",
        lambda ctx, ch, session, report: f"正文@{ch.get('url')}")

    results = {}
    src._repair_broken_chapters(None, catalog, None, results)

    assert set(results) == set(broken_idx), (
        f"只有失效章应被修补，实际 {sorted(results)}")
    for i in broken_idx:
        ch = catalog[i]
        assert results[i] == f"正文@{ch['url']}", (
            f"第 {i} 章正文串味：{results[i]!r} vs 期望 正文@{ch['url']}")
        assert "_broken" not in ch, f"第 {i} 章修补成功后应摘掉 _broken"
        assert ch["url"], f"第 {i} 章应写回真 URL"
        # 正常章不得被污染
    for i, ch in enumerate(catalog):
        if i not in broken_idx:
            assert i not in results, f"正常章 {i} 不应被修补"
            assert "_broken" not in ch, f"正常章 {i} 不应被打上 _broken"
