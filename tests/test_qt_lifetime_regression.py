"""回归测试：遍历顶层窗口时必须先校验 C++ 对象存活，否则段错误。

背景（全功能测试抓到的真 bug）：
    widgets.current_dark_theme / render_quality / flow_background /
    dynamic_backgrounds / update_dialog 都会遍历 app.topLevelWidgets()。
    窗口关闭/删除后，Python 包装可能仍存活而底层 C++ 对象已析构（悬垂
    指针）。直接访问 isVisible()/hasattr()/update() 会触发 **段错误**——
    这不是 Python 异常，try/except 兜不住，整个进程直接崩溃。

    实测：多个测试先后创建并销毁主窗口后批量运行，必在
    widgets.py 的 current_dark_theme 处 Segmentation fault。

本测试锁定：关闭并销毁一个顶层窗口后，上述函数仍能安全调用、返回合理值。
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

app = QApplication.instance() or QApplication([])


def _make_dangling_window():
    """创建一个顶层窗口，关闭并 deleteLater，使其 C++ 对象析构但包装仍被引用。"""
    w = QWidget()
    w._dark_theme = True
    w.show()
    app.processEvents()
    w.close()
    w.deleteLater()
    app.processEvents()
    app.sendPostedEvents(None, 0)   # 触发 deleteLater 真正析构
    app.processEvents()
    return w


def test_current_dark_theme_survives_dangling_window():
    """销毁窗口后 current_dark_theme 不得崩溃。"""
    from gui.widgets import current_dark_theme
    dangling = _make_dangling_window()
    # 关键：dangling 的 C++ 对象已析构，这里若没 isValid 保护会段错误
    result = current_dark_theme()
    assert isinstance(result, bool)
    del dangling


def test_section_title_survives_dangling_window():
    """销毁窗口后 section_title 构造控件的流程不得崩溃。"""
    from gui.widgets import section_title
    dangling = _make_dangling_window()
    label = section_title("测试分区")
    assert label is not None
    del dangling, label


def test_flow_background_window_active_survives():
    """flow_background._window_active 遍历顶层窗口不得崩溃。"""
    from gui.flow_background import FlowGradientWidget
    dangling = _make_dangling_window()
    result = FlowGradientWidget._window_active()
    assert isinstance(result, bool)
    del dangling


def test_dynamic_background_window_active_survives():
    """dynamic_backgrounds 的 _window_active 不得崩溃。"""
    from gui.dynamic_backgrounds import AnimatedBackground
    dangling = _make_dangling_window()
    result = AnimatedBackground._window_active()
    assert isinstance(result, bool)
    del dangling


def test_render_quality_invalidate_survives():
    """render_quality 重应用渲染设置时遍历顶层窗口不得崩溃。"""
    from gui import render_quality
    dangling = _make_dangling_window()
    # 不应抛异常，也不应段错误
    render_quality.apply_global(app)
    assert True
    del dangling
