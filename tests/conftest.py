# -*- coding: utf-8 -*-
"""全局 Qt 测试守护：统一 QApplication 生命周期，消除进程退出时段错误。

背景
----
多个测试文件各自执行 ``QApplication.instance() or QApplication([])``，并在
其中构造顶层 QWidget（下载对话框 / 主窗口 / 导航等）。`DownloadDialog` 构造
时会额外启动封面加载 / 卷目录等后台 QThread 去联网。offscreen 测试环境里：

- 这些线程在进程退出时仍卡在 urllib3.create_connection，被强制终止 → abort
  (``Fatal Python error: Aborted``，退出码 134)；
- 顶层 QWidget 若未被 deleteLater，Python GC 与 Qt 对象树双重析构 C++ 对象，
  报 ``QObject: shared QObject was deleted directly`` → 退出码 139。

用例断言本身全部通过，失败只发生在解释器收尾阶段，连跑多遍必然暴露。

方案（仅作用于测试进程，不改产品代码、不改任何断言）
--------------------------------------------------
1. 会话级单例 QApplication，避免各文件重复构造 / 悬空实例；
2. 在 DownloadDialog 导入后，把封面加载器与卷目录 worker 的 ``start()``
   在测试进程内 patch 成 no-op（这两类线程的联网结果从来不被断言依赖）；
3. 会话结束时关闭并 deleteLater 所有顶层窗口，冲刷 DeferredDelete 队列。
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def qt_app_session():
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    # 测试进程内禁用「构造对话框即触网」的后台线程 start()。
    # 断言只验证 UI 结构 / options / 导出字节，从不依赖这些线程的网络结果。
    # session 作用域不能用 monkeypatch（function 级），改为直接赋值 + 恢复。
    _patched = []
    try:
        import gui.download_dialog as dd

        noop = lambda self, *_a, **_k: None
        for name in ("_HeroCoverLoader", "_UserCoverEnhanceWorker",
                     "_BiliCatalogWorker", "_Wenku8CatalogWorker"):
            cls = getattr(dd, name, None)
            if cls is not None and hasattr(cls, "start"):
                _patched.append((cls, cls.start))
                cls.start = noop
    except Exception:  # noqa: BLE001 - 导入失败不应阻断测试
        pass

    yield app

    # 恢复被 patch 的 start（测试进程即将退出，恢复仅为Good Citizen）。
    for cls, original in _patched:
        try:
            cls.start = original
        except Exception:  # noqa: BLE001
            pass

    # 会话收尾：关闭并排队删除所有顶层窗口，让 Qt 先于 Python GC 回收 C++ 对象。
    for widget in list(app.topLevelWidgets()):
        try:
            widget.close()
            widget.deleteLater()
        except Exception:  # noqa: BLE001 - 收尾阶段绝不再抛异常
            pass
    for _ in range(3):
        try:
            app.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
        except Exception:  # noqa: BLE001
            pass
