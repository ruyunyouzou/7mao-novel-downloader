# -*- coding: utf-8 -*-
"""标题栏三个状态入口「紫罗兰永恒花园美化、功能不变」回归测试。

用户要求：只改界面（加紫罗兰永恒花园元素），不改变功能。本测试锁定：
- 三个按钮的信号、setter、文案 API 全部保留（功能面不变）；
- 外观上账号为紫金渐变胶囊，文库8/哔哩按登录/验证状态切换紫罗兰/宝石绿两态，
  并带烫金描边（紫罗兰花 + 烫金信笺 + 绿宝石眼眸三元素）；
- 主题切换后样式仍在（旧版切主题只重建 wenku8，哔哩样式丢失）。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def test_api_and_signals_unchanged(qapp):
    """功能面：信号与 setter 均保留。"""
    from gui.widgets import TitleBar

    for attr in ("account_clicked", "wenku8_clicked", "bili_clicked",
                 "set_account_label", "set_wenku8_label", "set_bili_label"):
        assert hasattr(TitleBar, attr), f"功能被破坏：缺少 {attr}"

    tb = TitleBar()
    for btn in ("account_btn", "wenku8_btn", "bili_btn"):
        assert hasattr(tb, btn)


def test_account_is_violet_gold_gradient_capsule(qapp):
    """账号入口：紫罗兰渐变胶囊 + 烫金描边。"""
    from gui.widgets import TitleBar

    tb = TitleBar()
    qss = tb.account_btn.styleSheet()
    assert "qlineargradient" in qss, "账号按钮应有紫罗兰渐变"
    assert "border-radius: 14px" in qss, "账号按钮应为胶囊圆角"
    assert "D4AF37" in qss or "F0D98C" in qss, "账号按钮应有烫金元素"


def test_idle_state_is_violet_with_gold(qapp):
    """未登录/未验证：紫罗兰待办态 + 烫金描边。"""
    from gui.widgets import TitleBar

    tb = TitleBar()
    tb.set_wenku8_label("文库8登录")
    tb.set_bili_label("哔哩验证")
    for qss in (tb.wenku8_btn.styleSheet(), tb.bili_btn.styleSheet()):
        assert "D4AF37" in qss or "F0D98C" in qss, "待办态应有烫金描边"
        assert "B39DDB" in qss or "4A2D6B" in qss, "待办态应为紫罗兰色"


def test_active_state_is_emerald(qapp):
    """已登录/已验证：绿宝石眼眸生效态（中英文文案都识别）。"""
    from gui.widgets import TitleBar

    tb = TitleBar()
    for w, b in (("文库8已登录", "哔哩已验证"), ("Logged in", "Verified")):
        tb.set_wenku8_label(w)
        tb.set_bili_label(b)
        assert "4FB3A0" in tb.wenku8_btn.styleSheet() or "2E7D6B" in tb.wenku8_btn.styleSheet()
        assert "4FB3A0" in tb.bili_btn.styleSheet() or "2E7D6B" in tb.bili_btn.styleSheet()


def test_theme_switch_keeps_status_styles(qapp):
    """主题切换后三个状态入口仍有各自样式（旧版 bili 会丢样式）。"""
    from gui.widgets import TitleBar

    tb = TitleBar()
    tb.set_bili_label("哔哩已验证")
    tb.refresh_theme(False)  # 切浅色
    assert "qlineargradient" in tb.account_btn.styleSheet()
    assert tb.wenku8_btn.styleSheet().strip(), "切主题后文库8按钮不应失去样式"
    assert tb.bili_btn.styleSheet().strip(), "切主题后哔哩按钮不应失去样式"
    assert "2E7D6B" in tb.bili_btn.styleSheet(), "浅色下已验证应为深宝石绿生效态"
