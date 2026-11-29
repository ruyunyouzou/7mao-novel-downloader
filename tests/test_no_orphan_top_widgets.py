# -*- coding: utf-8 -*-
"""历史白框回归：动态卡片必须绑定 parent，清理时不得拆成顶层窗口。

用户反馈：软件初版就有白框（那时还没有番茄/文库8），每次启动弹出后飞速
消失，且随版本更新越来越多。根因：更新日志页/统计页在渲染时批量创建无
parent 的 QWidget/QFrame，在 Windows 上它们是"顶层窗口"，重渲染/删除瞬间
闪一帧系统标题栏白框，随后 deleteLater 生效即消失；每加一条版本/卡片就多
一批，故"越来越多"。

修复契约（源码级断言，避免真渲染/触网）：
1. changelog 的 row 构造即绑定 self；
2. changelog/stats 清理旧控件时不得 setParent(None)（那会把控件拆成顶层）。
"""
import inspect
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))


def test_changelog_rows_have_parent():
    from gui.views import changelog_view as C

    src = inspect.getsource(C.ChangelogView._render)
    assert "QWidget(self)" in src, "时间轴 row 必须绑定 parent=self，避免成为顶层窗口"


def _code_lines(fn) -> str:
    """只保留代码行，去掉注释，避免注释里提到 setParent(None) 造成误报。"""
    return "\n".join(
        line.split("#")[0] for line in inspect.getsource(fn).splitlines()
    )


def test_changelog_clear_does_not_orphan_widgets():
    from gui.views import changelog_view as C

    src = _code_lines(C.ChangelogView._clear_list)
    assert "setParent(None)" not in src, "清空列表时 setParent(None) 会把控件变成顶层窗口闪白框"
    src2 = _code_lines(C.ChangelogView._clear_layout)
    assert "setParent(None)" not in src2


def test_stats_cards_have_parent_and_clear_keeps_it():
    from gui.views import stats_view as S

    sig_src = inspect.getsource(S._stat_card)
    assert "QFrame(parent)" in sig_src, "统计卡片必须支持并绑定 parent"

    refresh_src = _code_lines(S.StatsView.refresh)
    assert "setParent(None)" not in refresh_src, "统计页清空时不得把旧卡片拆成顶层窗口"


def test_other_views_do_not_orphan_widgets():
    """长尾修复：weread/notebook/plugins/reader 的清空循环同样不得 setParent(None)。

    用 AST 精确检测真实的 ``xxx.setParent(None)`` 调用，忽略文档字符串/注释里的
    文字提及，避免误报。
    """
    import ast

    files = [
        SRC / "gui" / "views" / "weread_view.py",
        SRC / "gui" / "views" / "notebook_view.py",
        SRC / "gui" / "views" / "plugins_view.py",
        SRC / "gui" / "views" / "reader_view.py",
    ]

    def _has_orphan(tree: ast.AST) -> bool:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                if (isinstance(f, ast.Attribute) and f.attr == "setParent"
                        and len(node.args) == 1
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value is None):
                    return True
        return False

    for f in files:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        assert not _has_orphan(tree), \
            f"{f.name} 清空控件时残留 setParent(None)，会闪白框"
