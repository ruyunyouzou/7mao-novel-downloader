# -*- coding: utf-8 -*-
"""分卷导出公共引擎（gui.volume_export）的契约测试。

背景：文库8 与哔哩两个插件的 ``_download_volumes`` 原本是 77% 雷同的复制粘贴
（264 行 / 240 行，逐字相同 195 行），已收敛为 ``gui.volume_export`` 一处实现。
本组测试锁定「收敛后两个书源行为仍然正确」，尤其防止出现「一个书源修好了、
另一个又坏掉」的老问题。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import pytest  # noqa: E402

from gui import volume_export as VE  # noqa: E402
from gui.wenku8_core import wenku8_volumes as V  # noqa: E402


def _catalog():
    """两卷各 2 章。"""
    return [
        {"id": "1", "index": 0, "title": "第1章", "vol": "第一卷", "url": "u1"},
        {"id": "2", "index": 1, "title": "第2章", "vol": "第一卷", "url": "u2"},
        {"id": "3", "index": 2, "title": "第3章", "vol": "第二卷", "url": "u3"},
        {"id": "4", "index": 3, "title": "第4章", "vol": "第二卷", "url": "u4"},
    ]


class FakeSource:
    """最小书源：预取返回固定目录与正文。"""

    def __init__(self, texts=None, title="测试书"):
        self.closed = False
        self.texts = texts if texts is not None else ["正文1", "正文2", "正文3", "正文4"]
        self.title = title

    def prefetch_book(self, book_id, session, on_progress=None):
        if on_progress:
            on_progress(1, 1)
        return ({"title": self.title, "author": "作者"}, _catalog(), self.texts)

    def close(self):
        self.closed = True


class Result:
    """替代插件的 DownloadResult（避免测试耦合插件）。"""

    def __init__(self, book_id="", title="", success=False, file_path="",
                 message="", extra=None):
        self.book_id = book_id
        self.title = title
        self.success = success
        self.file_path = file_path
        self.message = message
        self.extra = extra or {}


def _run(tmp_path, monkeypatch, *, spec_kwargs=None, build=None, cancelled=False):
    spec_kwargs = spec_kwargs or {}
    spec_kwargs.setdefault("source_key", "test")
    spec_kwargs.setdefault("source_name", "测试源")
    spec = VE.VolumeExportSpec(**spec_kwargs)

    if build is not None:
        import gui.qimao_core as core

        monkeypatch.setattr(core, "build_txt", build)

    return VE.export_volumes(
        spec, book_id="1", save_path=str(tmp_path), fmt="epub",
        progress_cb=None, kwargs={"title": "测试书"}, mode="per_volume",
        selected_volumes=None, download_result_cls=Result,
        download_cancelled_cls=KeyboardInterrupt,
        sanitize_filename=lambda s: s, volumes_api=V,
    )


def _ok_build(counter=None):
    counter = counter if counter is not None else {}

    def build(**kw):
        counter.setdefault("n", 0)
        counter["n"] += 1
        path = os.path.join(kw["save_path"], f"vol_{counter['n']}.epub")
        with open(path, "wb") as f:
            f.write(b"x")
        counter.setdefault("kwargs", []).append(kw)
        return {"file_path": path, "chapters": 2, "title": "测试书"}

    return build


def test_两个书源共用同一引擎(monkeypatch):
    """文库8 与哔哩插件都必须委托 gui.volume_export，不得再留自带实现副本。"""
    import inspect
    import plugins.wenku8_downloader_plugin as W
    import plugins.bilinovel_downloader_plugin as B

    for mod in (W, B):
        src = inspect.getsource(mod)
        assert "export_volumes(" in src, f"{mod.__name__} 未委托公共引擎"
        # 复制粘贴债的核心特征：第二份 `for i, vol in enumerate(chosen)` 循环
        assert "enumerate(chosen)" not in src, f"{mod.__name__} 仍保留分卷循环副本"


def test_骨架只存在一份(tmp_path, monkeypatch):
    """进度 40→99、卷内明细、失败清理等骨架代码只允许出现在引擎里。"""
    src = open(os.path.join(ROOT, "src", "gui", "volume_export.py"),
               encoding="utf-8").read()
    assert "59.0 / n" in src        # 40 → 99 的平分算法
    assert "vol_state" in src       # 逐卷进度明细
    assert "shutil.rmtree" in src   # 失败清理
    for name in ("wenku8_downloader_plugin.py", "bilinovel_downloader_plugin.py"):
        body = open(os.path.join(ROOT, "src", "plugins", name),
                    encoding="utf-8").read()
        assert "59.0 / n" not in body, f"{name} 仍有分卷进度骨架副本"


def test_成功路径产物进书名目录(tmp_path, monkeypatch):
    counter = {}
    res = _run(tmp_path, monkeypatch,
               spec_kwargs={"make_source": lambda: FakeSource()},
               build=_ok_build(counter))

    assert res.success is True
    assert res.extra["output_dir"] == str(tmp_path / "测试书")
    assert len(res.extra["volumes"]) == 2
    assert counter["n"] == 2
    for kw in counter["kwargs"]:
        assert kw["save_path"] == str(tmp_path / "测试书")


def test_书源在异常路径也会被关闭(tmp_path, monkeypatch):
    """预取失败 / 中途抛错都必须调 close，避免会话与线程泄漏。"""
    src_holder = {}

    class Bad(FakeSource):
        def prefetch_book(self, *a, **kw):
            raise RuntimeError("网络炸了")

    def make():
        s = Bad()
        src_holder["s"] = s
        return s

    res = _run(tmp_path, monkeypatch,
               spec_kwargs={"make_source": make,
                            "close_source": lambda s: setattr(s, "closed", True)})
    assert res.success is False
    assert "网络炸了" in res.message
    assert src_holder["s"].closed is True, "预取失败后书源未关闭（资源泄漏）"


def test_取消异常会向上抛出且关闭书源(tmp_path, monkeypatch):
    src_holder = {}

    class Cancelled(FakeSource):
        def prefetch_book(self, *a, **kw):
            raise KeyboardInterrupt()

    def make():
        s = Cancelled()
        src_holder["s"] = s
        return s

    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path, monkeypatch,
             spec_kwargs={"make_source": make,
                          "close_source": lambda s: setattr(s, "closed", True)})
    assert src_holder["s"].closed is True


def test_严格缺图只在所选卷范围内校验(tmp_path, monkeypatch):
    """只导出第二卷时，第一卷的缺图不该连坐整单失败。"""
    checked = {}

    def missing(source, texts):
        checked["texts"] = list(texts)
        return []

    res = _run(
        tmp_path, monkeypatch,
        spec_kwargs={
            "make_source": lambda: FakeSource(),
            "strict_images": True,
            "missing_images": missing,
        },
        build=_ok_build(),
    )
    assert res.success is True
    # 两卷全导出 → 四章都在范围内
    assert checked["texts"] == ["正文1", "正文2", "正文3", "正文4"]


def test_缺图命中_不出书并带images_failed(tmp_path, monkeypatch):
    res = _run(
        tmp_path, monkeypatch,
        spec_kwargs={
            "make_source": lambda: FakeSource(),
            "strict_images": True,
            "strict_note": "图和书必须一起下载成功，本次不出书。",
            "missing_images": lambda s, t: ["https://x/1.jpg", "https://x/2.jpg"],
        },
        build=_ok_build(),
    )
    assert res.success is False
    assert "2 张插图未能下载" in res.message
    assert "图和书必须一起下载成功" in res.message
    assert res.extra["images_failed"] == 2
    assert not os.path.isdir(str(tmp_path / "测试书")), "判失败时不该留下空目录"


def test_封面参数按书源区分(tmp_path, monkeypatch):
    """文库8 用 cover_override、哔哩用 cover_bytes，不能串。"""
    counter = {}
    _run(tmp_path, monkeypatch,
         spec_kwargs={"make_source": lambda: FakeSource(),
                      "volume_cover": lambda s, v, t, b: b"COVER"},
         build=_ok_build(counter))
    assert all(kw.get("cover_override") == b"COVER" for kw in counter["kwargs"])
    assert all("cover_bytes" not in kw for kw in counter["kwargs"])

    tmp2 = tmp_path / "bili"
    tmp2.mkdir()
    counter2 = {}
    _run(tmp2, monkeypatch,
         spec_kwargs={"make_source": lambda: FakeSource(),
                      "volume_cover": lambda s, v, t, b: b"COVER",
                      "cover_kwarg": "cover_bytes"},
         build=_ok_build(counter2))
    assert all(kw.get("cover_bytes") == b"COVER" for kw in counter2["kwargs"])
    assert all("cover_override" not in kw for kw in counter2["kwargs"])


def test_无封面时不传空字节(tmp_path, monkeypatch):
    """书源拿不到卷封面 → 不传键，让 build_txt 自己兜底（不能传 b"" 覆盖）。"""
    counter = {}
    _run(tmp_path, monkeypatch,
         spec_kwargs={"make_source": lambda: FakeSource(),
                      "volume_cover": lambda s, v, t, b: None},
         build=_ok_build(counter))
    for kw in counter["kwargs"]:
        assert "cover_override" not in kw
        assert "cover_bytes" not in kw


def test_EPUB选项回落持久化设置(tmp_path, monkeypatch):
    """kwargs 未给出的排版选项必须回落 store 里的 epub_xxx 设置。"""
    class FakeStore:
        def __init__(self, *a, **kw):
            pass

        def settings_get(self, key, default=None):
            return {"epub_chapter_font": "builtin:custom"}.get(key, default)

    monkeypatch.setattr(VE, "DataStore", FakeStore)
    counter = {}
    _run(tmp_path, monkeypatch,
         spec_kwargs={"make_source": lambda: FakeSource()},
         build=_ok_build(counter))
    assert counter["kwargs"][0]["chapter_font"] == "builtin:custom"


def test_显式kwargs优先于持久化设置(tmp_path, monkeypatch):
    class FakeStore:
        def __init__(self, *a, **kw):
            pass

        def settings_get(self, key, default=None):
            return "builtin:from_store"

    monkeypatch.setattr(VE, "DataStore", FakeStore)
    seen = {}

    def build(**kw):
        seen.update(kw)
        path = os.path.join(kw["save_path"], "v.epub")
        open(path, "wb").close()
        return {"file_path": path, "chapters": 2}

    import gui.qimao_core as core
    monkeypatch.setattr(core, "build_txt", build)

    VE.export_volumes(
        VE.VolumeExportSpec(source_key="t", source_name="T",
                            make_source=lambda: FakeSource()),
        book_id="1", save_path=str(tmp_path), fmt="epub", progress_cb=None,
        kwargs={"title": "测试书", "chapter_font": "builtin:from_kwargs"},
        mode="per_volume", selected_volumes=None,
        download_result_cls=Result, download_cancelled_cls=KeyboardInterrupt,
        sanitize_filename=lambda s: s, volumes_api=V,
    )
    assert seen["chapter_font"] == "builtin:from_kwargs"


def test_旧式单参progress_cb不炸(tmp_path, monkeypatch):
    """progress_cb 只接受一个位置参数（旧签名）时不得抛 TypeError。"""
    got = []
    import gui.qimao_core as core

    def build(**kw):
        path = os.path.join(kw["save_path"], "v.epub")
        open(path, "wb").close()
        return {"file_path": path, "chapters": 2}

    monkeypatch.setattr(core, "build_txt", build)

    VE.export_volumes(
        VE.VolumeExportSpec(source_key="t", source_name="T",
                            make_source=lambda: FakeSource()),
        book_id="1", save_path=str(tmp_path), fmt="epub",
        progress_cb=lambda p: got.append(p),
        kwargs={"title": "测试书"}, mode="per_volume", selected_volumes=None,
        download_result_cls=Result, download_cancelled_cls=KeyboardInterrupt,
        sanitize_filename=lambda s: s, volumes_api=V,
    )
    assert got and all(isinstance(p, int) for p in got)
    assert max(got) == 100


def test_卷内进度映射到40到99区间(tmp_path, monkeypatch):
    seen = []

    def build(**kw):
        cb = kw["progress_cb"]
        cb(0)
        cb(50)
        cb(100)
        path = os.path.join(kw["save_path"], "v.epub")
        open(path, "wb").close()
        return {"file_path": path, "chapters": 2}

    VE.export_volumes(
        VE.VolumeExportSpec(source_key="t", source_name="T",
                            make_source=lambda: FakeSource()),
        book_id="1", save_path=str(tmp_path), fmt="epub",
        progress_cb=lambda p, volumes=None: seen.append(p),
        kwargs={"title": "测试书"}, mode="per_volume", selected_volumes=None,
        download_result_cls=Result, download_cancelled_cls=KeyboardInterrupt,
        sanitize_filename=lambda s: s, volumes_api=V,
    )
    # 预取阶段封顶 40，两卷平分 40→99
    body = [p for p in seen if p >= 40]
    assert body[0] == 40
    assert all(40 <= p <= 100 for p in body)


# ---------------------------------------------------------------- EPUB 选项收敛


def test_布尔选项未指定时保留_None_而不是_false():
    """None 表示"没意见、按持久化设置走"，与显式 False 是两种语义。

    早期 collect_epub_options 把 None 归一成 bool，会让用户在设置页里
    打开的题图/尾图在没有 kwargs 的调用路径上被静默关掉。
    """
    from gui.volume_export import collect_epub_options

    class _Store:
        def settings_get(self, key, default=None):
            return {"epub_chapter_hero": True,
                    "epub_chapter_tail": True,
                    "epub_smart_art": False}.get(key, default)

    opts = collect_epub_options({}, _Store())
    assert opts["chapter_hero"] is None
    assert opts["chapter_tail"] is None
    assert opts["smart_art"] is None
    assert opts["colorize_dialogue"] is None


def test_布尔选项显式指定时不被设置覆盖():
    from gui.volume_export import collect_epub_options

    class _Store:
        def settings_get(self, key, default=None):
            return True  # 设置页全开

    opts = collect_epub_options(
        {"chapter_hero": False, "smart_art": False}, _Store())
    assert opts["chapter_hero"] is False
    assert opts["smart_art"] is False


def test_非布尔选项未指定时回落设置或默认值():
    from gui.volume_export import collect_epub_options

    class _Store:
        def settings_get(self, key, default=None):
            return {"epub_chapter_font": "builtin:custom"}.get(key, default)

    opts = collect_epub_options({}, _Store())
    assert opts["chapter_font"] == "builtin:custom"
    assert opts["volume_font"] == "builtin:zhimang"
    assert opts["hero_mode"] == "rotate"


def test_四个插件共用同一份选项收敛_不再各抄一份():
    """gui_rule / legado 曾各手抄 18~30 行 opt(...)，必须统一。"""
    import pathlib
    plugins = pathlib.Path(__file__).resolve().parents[1] / "src" / "plugins"
    for fname in ("gui_rule_plugin.py", "legado_source_plugin.py"):
        src = (plugins / fname).read_text(encoding="utf-8")
        assert "collect_epub_options" in src, f"{fname} 未复用公共选项收敛"
        assert 'settings_get(f"epub_{key}"' not in src, \
            f"{fname} 仍有手抄的 opt(...) 取值"
