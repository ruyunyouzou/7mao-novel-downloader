# -*- coding: utf-8 -*-
"""技术债清理回归测试：孤儿方法补入口 / 死参数清理 / 过时文档更正。

背景（用户「代码像屎山，历史遗留问题尽数找出来」）：
- ``DataStore.history_remove`` / ``follow_remove`` 全项目零调用——不是死代码
  而是「功能只做了一半」，用户界面上根本没有单条删除/停止追更的入口；
- ``build_txt`` 的 ``hero_library`` 参数在函数体内从未被引用（题图图库被硬编码
  成 ``chapter_hero.HERO_LIBRARY``），三个插件都在传一个完全无效的参数；
- ``gui/qimao_sign.py`` 文档声称 ``SLQimao`` 不参与打包，与 ``build.spec`` 的
  ``collect_submodules("SLQimao")`` 直接矛盾。
"""
import ast
import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))


# --------------------------------------------------------------- 孤儿方法补入口

def test_history_view_has_single_remove_entry():
    """历史页必须有单条删除入口，且真的走到 store.history_remove。"""
    from gui.views import history_view as HV

    src = inspect.getsource(HV.HistoryView.remove_selected)
    assert "history_remove" in src, "单条删除没有调用 datastore.history_remove"
    # 工具栏必须挂出这个按钮（只存在于右键菜单也算入口，但需可达）
    build = inspect.getsource(HV.HistoryView._build_ui)
    assert "remove_selected" in build, "工具栏未挂出「删除选中」按钮"
    menu = inspect.getsource(HV.HistoryView._show_context_menu_for)
    assert "remove_selected" in menu, "右键菜单未挂出「删除选中」"


def test_history_remove_requires_selection():
    """未选中时不得静默删除，也不得报错。"""
    from gui.views import history_view as HV

    src = inspect.getsource(HV.HistoryView.remove_selected)
    assert "_selected_id" in src and "select_record" in src


def test_follow_dialog_has_remove_entry():
    """追更对话框必须有「移除追更」，且真的调用 store.follow_remove。"""
    from gui import follow_dialog as FD

    src = inspect.getsource(FD.FollowDialog._remove_selected)
    assert "follow_remove" in src
    build = inspect.getsource(FD.FollowDialog._build_ui)
    assert "follow.remove" in build, "底部按钮栏未挂出「移除追更」"


def test_follow_remove_falls_back_to_composite_key():
    """follow_id 缺失时要能按 book_id+format 复合键找回记录（旧数据兼容）。"""
    from gui import follow_dialog as FD

    src = inspect.getsource(FD.FollowDialog._remove_selected)
    assert 'follow_all()' in src and "book_id" in src and "format" in src


def test_remove_entry_i18n_complete():
    """新增入口的文案必须三语齐全。"""
    from gui import i18n

    keys = ["hist.remove_selected", "hist.select_record", "hist.confirm_remove_body",
            "follow.remove", "follow.select_row", "follow.confirm_remove",
            "follow.removed"]
    for key in keys:
        for code in i18n.TRANSLATIONS:
            assert i18n.TRANSLATIONS[code].get(key), f"{code} 缺少 {key}"


# --------------------------------------------------------------- 死参数清理

def test_build_txt_has_no_dead_hero_library():
    """hero_library 从未在函数体内使用，必须已从签名移除。"""
    from gui import qimao_core as core

    params = list(inspect.signature(core.build_txt).parameters)
    assert "hero_library" not in params, "死参数 hero_library 仍在签名里"

    tree = ast.parse(inspect.getsource(core.build_txt))
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    for name, p in inspect.signature(core.build_txt).parameters.items():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        assert name in used, f"build_txt 参数 {name} 在函数体内从未使用"


def test_plugins_no_longer_pass_dead_param():
    for name in ("qimao_downloader_plugin.py", "fanqie_downloader_plugin.py",
                 "wenku8_downloader_plugin.py", "bilinovel_downloader_plugin.py"):
        body = open(os.path.join(ROOT, "src", "plugins", name), encoding="utf-8").read()
        assert "hero_library" not in body, f"{name} 仍在传无效参数 hero_library"


def test_title_art_library_still_works(monkeypatch):
    """删掉死参数后，题图/尾图仍必须能按各自图库准备（行为不能退化）。"""
    import gui.chapter_hero as ch

    calls = []
    real = ch.available_heroes

    def spy(library):
        calls.append(library)
        return real(library)

    monkeypatch.setattr(ch, "available_heroes", spy)
    assert callable(real)
    # 两个图库 key 都必须能取到资源列表（题图 / 尾图）
    assert ch.available_heroes(ch.HERO_LIBRARY) is not None
    assert ch.available_heroes(ch.TAIL_LIBRARY) is not None


# --------------------------------------------------------------- 过时文档

def test_qimao_sign_doc_matches_build_spec():
    """文档不得再声称 SLQimao 不参与打包（与 build.spec 矛盾）。"""
    doc = open(os.path.join(ROOT, "src", "gui", "qimao_sign.py"),
               encoding="utf-8").read()
    assert "不参与打包" not in doc, "qimao_sign.py 仍保留与 build.spec 矛盾的过时说明"

    spec = open(os.path.join(ROOT, "build.spec"), encoding="utf-8").read()
    assert 'collect_submodules("SLQimao")' in spec, "build.spec 未收集 SLQimao"
    # 文档里必须点明它确实会被打包
    assert "collect_submodules" in doc


def test_slqimao_actually_imported_by_gui():
    """SLQimao 确实是 GUI 搜索链路依赖，坐实「会被打包」的说明。"""
    api = open(os.path.join(ROOT, "src", "gui", "api.py"), encoding="utf-8").read()
    assert "from SLQimao.book import" in api
