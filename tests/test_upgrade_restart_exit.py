# -*- coding: utf-8 -*-
"""升级完成后退出逻辑回归测试。

覆盖升级完成"第一次点确定关窗后卡住、要再走一遍才重启"的修复：
- 必须延迟一帧（不直接 quit，避免嵌套模态循环吞掉退出请求）
- 延迟回调里必须先标记 _force_quit，再走主窗口 close() 完整清理路径
- 主窗口为 None / 已销毁时不崩溃

不触网、不启动真实事件循环：通过注入同步调度器捕获延迟回调。
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeWin:
    def __init__(self):
        self._force_quit = False
        self.closed = False

    def close(self):
        # close 前必须已强制标记，否则会走托盘"隐藏"分支导致进程残留
        assert self._force_quit is True
        self.closed = True


def test_exit_delays_and_uses_main_window_close(qapp):
    from gui.update_dialog import request_restart_exit

    win = _FakeWin()
    fired = []
    request_restart_exit(win, schedule=lambda cb: fired.append(cb))

    assert len(fired) == 1, "必须延迟一帧调度，不能直接退出"
    fired[0]()  # 模拟延迟回调在下一个事件循环迭代触发
    assert win.closed is True, "延迟回调必须调用主窗口 close() 走完整清理"
    assert win._force_quit is True


def test_exit_without_main_window_is_safe(qapp):
    from gui.update_dialog import request_restart_exit

    fired = []
    request_restart_exit(None, schedule=lambda cb: fired.append(cb))
    fired[0]()  # 不应抛异常


def test_exit_swallows_destroyed_window(qapp):
    from gui.update_dialog import request_restart_exit

    class DeadWin:
        _force_quit = False

        def close(self):
            raise RuntimeError("C++ 对象已销毁")

    fired = []
    request_restart_exit(DeadWin(), schedule=lambda cb: fired.append(cb))
    fired[0]()  # RuntimeError 应被吞掉，不影响兜底 quit
