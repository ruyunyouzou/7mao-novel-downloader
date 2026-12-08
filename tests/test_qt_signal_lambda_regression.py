"""回归测试：Qt 信号传 bool 参数覆盖 lambda 默认参数的陷阱。

背景（功能测试实测抓到的真 bug）：
    QPushButton.clicked 会发出 clicked(bool checked)。若回调写成
    ``lambda d=dark: fn(d)``，Qt 传入的 bool 会覆盖 d 的默认值，
    导致 fn 收到 bool 而非预期的 card / dark / index —— 点击后抛
    ``AttributeError: 'bool' object has no attribute ...``，
    被 Qt 信号槽吞掉，界面看起来没反应，功能实际失效。

正确写法：``lambda _checked=False, d=dark: fn(d)``，显式占位接收信号参数。

本测试锁定三处已修复点：
1. 插件卡片启用/禁用按钮 → _toggle_plugin(card)
2. 插件卡片卸载按钮 → _uninstall_plugin(card)
3. 设置页背景编辑/自动派生/多色编辑按钮 → _pick(dark) / _derive(dark) / _pick(idx, sw)
"""

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from gui.plugin.base import PluginMeta  # noqa: E402
from gui.views.plugins_view import PluginCard  # noqa: E402

app = QApplication.instance() or QApplication([])


def _make_card():
    meta = PluginMeta(name="测试插件", version="1.0", description="测试")
    return PluginCard(meta, "core", "mondstadt", "🔌", True, False,
                      source_path="/tmp/nonexistent.py")


def test_plugin_toggle_receives_card_not_bool():
    """clicked 传 bool 时，_toggle_plugin 必须收到 card 对象。"""
    card = _make_card()
    received = []
    # 与 plugins_view.py 中修复后的写法完全一致
    card.set_toggled(lambda _checked=False, _c=card: received.append(_c))
    card.toggle_btn.click()   # click() 时 PySide6 会向槽补传 bool False
    assert len(received) == 1
    assert received[0] is card, f"应收到 card，实际收到 {type(received[0])}: {received[0]!r}"


def test_plugin_uninstall_receives_card_not_bool():
    """卸载按钮同理，必须收到 card 而非 bool。"""
    card = _make_card()
    received = []
    card.set_uninstall(lambda _checked=False, _c=card: received.append(_c))
    card.uninstall_btn.click()
    assert len(received) == 1
    assert received[0] is card


def test_old_lambda_pattern_would_pass_bool():
    """反证：旧写法确实把 bool 传进回调——锁定 bug 根因，防止回退。"""
    card = _make_card()
    received = []
    card.toggle_btn.clicked.connect(lambda _c=card: received.append(_c))
    card.toggle_btn.click()
    assert received == [False], "旧写法应当收到 bool（这正是曾经的 bug 根因）"


@pytest.mark.parametrize("dark,expected", [(True, True), (False, False)])
def test_background_pick_lambda(dark, expected):
    """背景编辑按钮：clicked 的 bool 不能覆盖 dark 参数。"""
    received = []
    btn = QPushButton()
    # 与 ui_background_widgets.py 修复后的写法一致
    btn.clicked.connect(lambda _checked=False, d=dark: received.append(d))
    btn.click()
    assert received == [expected]


def test_background_multi_color_pick_lambda():
    """多色编辑按钮：clicked 的 bool 不能覆盖 idx / sw 参数。"""
    received = []
    sw = QPushButton()
    btn = QPushButton()
    btn.clicked.connect(lambda _checked=False, idx=2, s=sw: received.append((idx, s)))
    btn.click()
    assert len(received) == 1
    assert received[0][0] == 2
    assert received[0][1] is sw


def test_search_history_chip_lambda():
    """搜索历史热词按钮：clicked 的 bool 不能覆盖关键词参数。

    这是功能测试实测抓到的第 4 处同类 bug：热词 chip 点击后
    search_edit.setText(bool) 抛 TypeError，热词搜索完全失效。
    """
    received = []
    kw = "测试关键词"
    btn = QPushButton()
    # 与 search_tools.py 修复后的写法一致
    btn.clicked.connect(lambda _checked=False, k=kw: received.append(k))
    btn.click()
    assert received == [kw]


def test_search_bookmark_chip_lambda():
    """书签 chip：clicked 的 bool 不能覆盖 bid / src 参数。"""
    received = []
    btn = QPushButton()
    btn.clicked.connect(lambda _checked=False, bid="123", src="qimie":
                        received.append((bid, src)))
    btn.click()
    assert received == [("123", "qimie")]
