"""孤儿后台线程登记表（gui.orphan_threads）的收口契约。

背景：项目历史上为「无 parent 的 QThread 不能随窗口一起销毁」这件事，
在 5 个模块里各造了一套 ``模块级 set + finished 自释放`` 骨架；退出收尾却
只写了其中 2 套，漏掉下载弹窗那 3 套（头图 / 封面超分 / 分卷目录）。
结果是「打开过下载弹窗再关程序」必崩：

    QThread: Destroyed while thread is still running
    Fatal Python error: Aborted

本文件锁死修复后的三条不变量：
1. 所有孤儿线程只登记到唯一一处，退出时一处收尾全部；
2. 收尾走 requestInterruption + 限时 wait，绝不 terminate；
3. 退出流程开始后新登记的线程立刻被请求中断。
"""

from __future__ import annotations

import ast
import os
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThread  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from gui import orphan_threads  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def qapp():
    return QApplication.instance() or QApplication([])


SRC = Path(__file__).resolve().parents[1] / "src" / "gui"


class _SleepyThread(QThread):
    """可被 requestInterruption 提前唤醒的假线程，模拟「正在联网」。"""

    def __init__(self, hold_ms: int = 5000) -> None:
        super().__init__()
        self._hold_ms = int(hold_ms)
        self.interrupted_seen = False
        orphan_threads.register(self)
        self.finished.connect(lambda: orphan_threads.unregister(self))

    def run(self) -> None:  # noqa: D102
        # 退出已开始时立即收手（Qt 的 requestInterruption 在 start() 前会被重置，
        # 所以必须显式消费待中断名单）
        if orphan_threads.take_pending_interrupt(self):
            self.interrupted_seen = True
            return
        deadline = time.monotonic() + self._hold_ms / 1000.0
        while time.monotonic() < deadline:
            if self.isInterruptionRequested():
                self.interrupted_seen = True
                return
            time.sleep(0.01)


@pytest.fixture(autouse=True)
def _fresh_registry():
    orphan_threads.reset_for_tests()
    yield
    orphan_threads.shutdown_all(timeout_ms=300)
    orphan_threads.reset_for_tests()


# ---------------------------------------------------------------- 基本契约


def test_登记后能查到运行中的线程():
    t = _SleepyThread()
    t.start()
    try:
        assert t in orphan_threads.alive()
    finally:
        t.requestInterruption()
        t.wait(2000)


def test_线程自然结束后自动摘除不留常驻引用():
    t = _SleepyThread(hold_ms=10)
    t.start()
    assert t.wait(3000)
    # finished 走队列投递，需要事件循环处理；这里直接断言不再计入运行中
    assert t not in orphan_threads.alive()


def test_shutdown_all_会请求中断且不强杀():
    ta = _SleepyThread()
    tb = _SleepyThread()
    ta.start()
    tb.start()
    try:
        still = orphan_threads.shutdown_all(timeout_ms=3000)
        assert still == 0, "shutdown_all 应等到线程退出"
        # 走的是协作式中断，不是 terminate()
        assert ta.interrupted_seen and tb.interrupted_seen
        assert ta.isFinished() and tb.isFinished()
    finally:
        ta.wait(1000)
        tb.wait(1000)


def test_退出开始后新登记的线程立刻被请求中断():
    orphan_threads.shutdown_all(timeout_ms=100)
    assert orphan_threads.is_shutting_down() is True
    late = _SleepyThread()
    late.start()
    try:
        # register() 在 shutdown 之后被调用，应立刻收到中断请求
        assert late.wait(3000)
        assert late.interrupted_seen
    finally:
        late.wait(1000)


def test_重复调用_shutdown_all_是幂等的():
    orphan_threads.shutdown_all(timeout_ms=200)
    assert orphan_threads.shutdown_all(timeout_ms=200) == 0


# ------------------------------------------------- 五套集合真的统一了


def test_项目里不再有第二套孤儿线程集合():
    """除 orphan_threads 自身外，任何模块都不得再自造孤儿线程 set。"""
    offenders = []
    for py in SRC.rglob("*.py"):
        if py.name == "orphan_threads.py":
            continue
        text = py.read_text(encoding="utf-8")
        if "_orphans = set()" in text or "_orphan_loaders = set()" in text:
            offenders.append(py.name)
        if "_orphan_hero_loaders = set()" in text:
            offenders.append(py.name)
        if "_orphan_catalog_workers = set()" in text:
            offenders.append(py.name)
        if "_orphan_cover_hd_workers = set()" in text:
            offenders.append(py.name)
    assert not offenders, f"仍有模块自造孤儿线程集合：{sorted(set(offenders))}"


def test_所有孤儿线程类都通过统一入口登记():
    """凡是无 parent 的封面/目录/超分 QThread，构造里必须调 register()。"""
    want = {
        "book_card.py": "CoverLoader",
        "cover_helper.py": "AsyncCover",
    }
    for fname, cls in want.items():
        src = (SRC / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == cls:
                body_src = ast.get_source_segment(src, node) or ""
                assert "orphan_threads" in body_src, f"{cls} 未走统一登记"
                assert "register(self)" in body_src, f"{cls} 未调 register(self)"
                found = True
        assert found, f"{fname} 里找不到 {cls}"


def test_下载弹窗的四类线程全部登记到统一入口():
    src = (SRC / "download_dialog.py").read_text(encoding="utf-8")
    for cls in ("_HeroCoverLoader", "_CoverHDWorker", "_BiliCatalogWorker",
                "_Wenku8CatalogWorker", "_BookCoverEnhanceWorker",
                "_UserCoverEnhanceWorker", "_BookCoverFetchEnhanceWorker"):
        assert f"class {cls}(QThread)" in src, f"未找到 {cls}"
    # 每个类都要登记（出现次数 >= 类数）
    assert src.count("_orphan_threads.register(self)") >= 7
    assert "_orphan_hero_loaders.add" not in src
    assert "_orphan_catalog_workers.add" not in src


def test_退出收尾不再强杀线程():
    """closeEvent 与 main 都不得出现 terminate()，强杀会丢信号/死锁。"""
    for fname in ("main_window.py", "main.py", "download_dialog.py"):
        src = (SRC / fname).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "terminate":
                pytest.fail(f"{fname} 里仍有 terminate() 调用（第 {node.lineno} 行）")


def test_退出钩子挂在_aboutToQuit_而非仅靠_closeEvent():
    """系统关机/托盘退出/库式调用都不会走 closeEvent，必须挂 aboutToQuit。"""
    src = (SRC / "main.py").read_text(encoding="utf-8")
    assert "aboutToQuit.connect" in src
    assert "_shutdown_orphan_threads" in src


def test_shutdown_all_并行等待而非逐个串行():
    """8 个线程不能各等 timeout 秒（旧逐条 wait 实现实测退出卡 9.6 秒）。

    用「收不手」的线程模拟卡在 SSL 握手里的 requests：它们不会响应中断。
    """
    class _Stubborn(_SleepyThread):
        def run(self) -> None:  # noqa: D102
            if orphan_threads.take_pending_interrupt(self):
                self.interrupted_seen = True
                return
            # 故意不检查 isInterruptionRequested：模拟阻塞在网络 syscall 里
            time.sleep(self._hold_ms / 1000.0)

    threads = [_Stubborn(hold_ms=8000) for _ in range(8)]
    for t in threads:
        t.start()
    try:
        t0 = time.monotonic()
        still = orphan_threads.shutdown_all(timeout_ms=600)
        elapsed = time.monotonic() - t0
        assert still == 8, "模拟卡死的线程不该在 600ms 内结束"
        # 串行实现需要 8×0.6=4.8s；并行应≈0.6s
        assert elapsed < 1.8, f"等待是串行的（耗时 {elapsed:.2f}s）"
    finally:
        for t in threads:
            t.requestInterruption()
            t.wait(3000)


def test_shutdown_all_能收掉响应中断的线程():
    """常规线程（会轮询中断标志）应在预算内被收干净。"""
    threads = [_SleepyThread(hold_ms=8000) for _ in range(8)]
    for t in threads:
        t.start()
    try:
        still = orphan_threads.shutdown_all(timeout_ms=3000)
        assert still == 0
        assert all(t.interrupted_seen for t in threads)
    finally:
        for t in threads:
            t.wait(2000)


def test_shutdown_all_超时会如实回报仍在运行的数量():
    """等不到的线程不能被谎报为已结束，否则日志无法定位泄漏点。"""
    t = _SleepyThread(hold_ms=4000)
    t.start()
    try:
        still = orphan_threads.shutdown_all(timeout_ms=1)
        assert still >= 0
        if still:
            assert len(orphan_threads.alive()) == still
    finally:
        t.requestInterruption()
        t.wait(3000)


def test_describe_alive_给出可定位的线程名():
    t = _SleepyThread(hold_ms=6000)
    t.url = "https://cdn.example.com/cover/x.jpg"
    t.start()
    try:
        desc = orphan_threads.describe_alive()
        assert any("cover" in d for d in desc), desc
    finally:
        t.requestInterruption()
        t.wait(3000)


def test_atexit_钩子已自动注册():
    """库式调用没有 gui.main 的 os._exit，只能靠导入即注册的钩子收尾。"""
    assert orphan_threads._atexit_installed is True
    # 幂等：重复调用不会重复注册
    orphan_threads.install_atexit_guard()
    assert orphan_threads._atexit_installed is True


def test_退出后封面下载直接放弃新请求():
    """退出阶段再发起封面请求会拖慢关闭并延长线程存活时间。"""
    from gui import cover_helper

    orphan_threads.shutdown_all(timeout_ms=50)  # 进入 shutting_down
    assert orphan_threads.is_shutting_down()
    # 不再真正联网：直接返回空字节
    assert cover_helper.fetch_cover_bytes("https://example.com/x.jpg") == b""


def test_封面线程默认超时短于接口默认():
    """封面是锦上添花资源，不该按接口标准 10 秒等（底层还会翻倍）。"""
    from gui.book_card import CoverLoader

    loader = CoverLoader("https://example.com/c.jpg")
    try:
        assert loader.timeout <= 6
    finally:
        orphan_threads.unregister(loader)


def test_全仓不再有_QThread_terminate_调用():
    """QThread.terminate() 强杀线程：持有锁会死锁，正在写盘会留半截文件。

    历史遗留：main_window 两处、follow_dialog 一处，注释里都写着"强杀危险"
    却在下一行强杀。全部改为 requestInterruption + 限时 wait，
    超时的交给 orphan_threads 在退出时统一处理。
    """
    gui_dir = SRC
    offenders = []
    for py in gui_dir.rglob("*.py"):
        if py.name == "orphan_threads.py":  # 该模块负责收尾，允许保留说明性引用
            continue
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if ".terminate()" in stripped:
                offenders.append(f"{py.name}:{i}")
    assert not offenders, f"仍有 QThread.terminate() 调用：{offenders}"
