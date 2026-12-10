"""全局孤儿 QThread 登记表：解决「关窗口/退出后进程 abort」这一类历史遗留问题。

背景（为什么会有这个模块）
--------------------------
项目历史上先后在 5 个地方各自造了一套「不设 parent 的 QThread + 模块级 set
持有引用 + finished 自释放」的写法：

* ``book_card._orphan_loaders``            —— 搜索结果书卡封面
* ``cover_helper.AsyncCover._orphans``     —— 历史/队列/封面墙封面
* ``download_dialog._orphan_hero_loaders`` —— 下载弹窗头图
* ``download_dialog._orphan_cover_hd_workers`` —— 封面 AI 超分
* ``download_dialog._orphan_catalog_workers``  —— 分卷目录加载

每加一个功能就复制一遍这套骨架，于是「退出时统一收尾」也必须记得逐套去写。
实际结果就是漏掉了后三套：主窗口 ``closeEvent`` 只等了前两套，下载弹窗打开过
后再关程序，仍在联网的目录/超分线程会在对象析构时 abort 进程
（``QThread: Destroyed while thread is still running``）。

本模块把这件事收敛成**一处**：任何孤儿线程只需 ``register(self)``，退出时
``shutdown_all()`` 一律处理，新增线程类型不必再改退出逻辑。

设计取舍
--------
* 只登记、不持有语义：登记表强引用线程，保证它不会在运行中被 GC；
  线程 ``finished`` 后由自身回调 ``unregister``，不留常驻内存。
* 绝不 ``terminate()``：强杀会丢信号、偶发死锁。先 ``requestInterruption()``
  让线程在网络返回后自行退出，再限时 ``wait``；等不到的如实回报数量。
* 幂等：``shutdown_all()`` 可重复调用（closeEvent → app.exec 返回 → 进程退出
  三处都会调），已结束的线程只是被跳过。
"""

from __future__ import annotations

import atexit
import threading
import time
from typing import List, Optional

from PySide6.QtCore import QThread

#: 已登记的孤儿线程。用锁保护：线程可能在任意线程里 finished（Qt 队列投递到
#: 所属线程，但退出阶段事件循环已停，回调可能落到别处）。
_registry: "set[QThread]" = set()
_lock = threading.RLock()

#: 是否已进入「程序正在退出」状态。置位后新登记的线程会被直接标记为要中断，
#: 避免退出过程中又冒出新的后台请求（例如退出动画触发的封面重载）。
_shutting_down = False

#: atexit 收尾钩子是否已注册（避免重复注册）
_atexit_installed = False


#: 退出开始后新登记的线程：自己记一份「待中断」名单。
#: 不能只靠 ``thread.requestInterruption()`` —— Qt 在 ``start()`` 时会重置中断
#: 标志（QThread::start 内部 clear interruption），start 之前发的请求会丢。
#: 因此由 ``take_pending_interrupt()`` 提供，线程在 run() 入口自查一次。
_pending_interrupt: "set[int]" = set()


def register(thread: QThread) -> None:
    """把孤儿线程纳入全局登记，保证它在线程结束前不会被 GC 销毁。

    必须在 ``start()`` 之前调用（构造末尾即可），并在构造里连好
    ``finished`` → 自身的 ``unregister``，否则登记表会常驻强引用。
    """
    with _lock:
        _registry.add(thread)
        shutting = _shutting_down
        if shutting:
            # 退出流程已经开始：记入待中断名单，线程 run() 开头自查即可收手。
            # 同时照发一次 requestInterruption（对已 start 的线程立刻生效）。
            _pending_interrupt.add(id(thread))
    if shutting:
        try:
            thread.requestInterruption()
        except RuntimeError:
            pass


def take_pending_interrupt(thread: QThread) -> bool:
    """线程在 run() 开头调用：退出已开始则返回 True（一次性消费）。"""
    with _lock:
        hit = id(thread) in _pending_interrupt
        _pending_interrupt.discard(id(thread))
    if hit:
        try:
            thread.requestInterruption()
        except RuntimeError:
            pass
    return hit


def unregister(thread: QThread) -> None:
    """线程自然结束后从登记表摘除（由 finished 回调调用）。"""
    with _lock:
        _registry.discard(thread)
        _pending_interrupt.discard(id(thread))


def is_shutting_down() -> bool:
    """供长任务在工作循环里轮询，决定是否提前放弃后续请求。"""
    return _shutting_down


def _request_stop(thread: QThread) -> bool:
    """请求线程停止，返回是否仍在运行。C++ 对象已销毁时按「已结束」处理。"""
    try:
        if not thread.isRunning():
            return False
        thread.requestInterruption()
        thread.quit()
        return True
    except RuntimeError:  # 底层 QThread 已析构
        return False


def alive() -> List[QThread]:
    """返回仍在运行的孤儿线程快照（含 C++ 已销毁但 Python 仍持有的）。"""
    with _lock:
        items = list(_registry)
    out: List[QThread] = []
    for t in items:
        try:
            if t.isRunning():
                out.append(t)
        except RuntimeError:
            continue
    return out


def shutdown_all(timeout_ms: int = 1500) -> int:
    """退出前统一收尾所有孤儿线程，返回超时后仍在运行的数量。

    做法是**并行**等待而不是逐个 ``wait``：所有线程同时收到中断请求，然后
    每轮只等很短一小段，循环到总预算用完。早期实现逐个 ``wait(timeout)``，
    8 个卡在 SSL 握手的线程会让退出整整卡 8×timeout（实测 9.6 秒），
    用户侧就是「点了关闭半天没反应」。

    超时后仍活着的线程不做 terminate（强杀会丢信号、偶发死锁）：
    调用方（``main._hard_exit``）会用 ``os._exit`` 跳过 GC 与 atexit 收尾，
    进程照样干净退出；这里如实回报数量供日志定位。
    """
    global _shutting_down
    _shutting_down = True
    with _lock:
        items = list(_registry)
    pending: List[QThread] = []
    for t in items:
        if _request_stop(t):
            pending.append(t)
    if not pending:
        return 0
    budget = max(0, int(timeout_ms))
    deadline = time.monotonic() + budget / 1000.0
    while True:
        pending = [t for t in pending if _still_running(t)]
        if not pending:
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # 单轮最多等 50ms：保证所有线程是"轮流推进"的，总耗时≈预算而非 累加
        _sleep(min(0.05, remaining))
    return len(pending)


def _still_running(thread: QThread) -> bool:
    try:
        return thread.isRunning()
    except RuntimeError:
        return False


def _sleep(seconds: float) -> None:
    if seconds > 0:
        time.sleep(seconds)


def describe_alive() -> List[str]:
    """返回仍在运行的孤儿线程的 ``类名(关键属性)``，用于退出日志。"""
    out: List[str] = []
    for t in alive():
        try:
            name = type(t).__name__
            hint = (getattr(t, "url", "") or getattr(t, "book_id", "")
                    or getattr(t, "mode", "") or "")
            out.append(f"{name}({str(hint)[:60]})" if hint else name)
        except RuntimeError:
            continue
    return out


def install_atexit_guard(timeout_ms: int = 1200) -> None:
    """注册解释器退出钩子：在 GC 销毁运行中的 QThread 之前先收尾它们。

    CPython 退出顺序是「atexit 回调」先于「模块全局/对象 GC」。把收尾放进
    atexit，就能赶在以 GC 销毁线程对象（那一步会 abort）之前把线程等停。

    这对**产品入口是冗余的**（``gui.main`` 结尾 ``os._exit`` 直接跳过 GC），
    但对测试脚本、诊断工具、以及任何 ``import gui`` 后自行 ``app.exec()``
    的库式调用是必需的唯一保护——它们没有 ``os._exit``。

    幂等：重复调用只注册一次。
    """
    global _atexit_installed
    if _atexit_installed:
        return
    _atexit_installed = True

    def _on_exit() -> None:
        try:
            shutdown_all(timeout_ms)
        except Exception:  # noqa: BLE001 - 退出钩子绝不能抛
            pass

    atexit.register(_on_exit)


def reset_for_tests() -> None:
    """仅测试用：清空登记表并复位退出标志，避免用例间互相污染。"""
    global _shutting_down
    with _lock:
        _registry.clear()
        _pending_interrupt.clear()
    _shutting_down = False


def _current_registry_size() -> Optional[int]:
    """仅测试/诊断用：当前登记的线程总数（含已结束但未摘除的）。"""
    with _lock:
        return len(_registry)


def registry_set() -> "set[QThread]":
    """暴露登记表本体，供历史代码以 ``_orphan_loaders`` 名义继续增删。

    迁移期兼容用：新代码请直接调 ``register`` / ``unregister``，不要再用这个。
    """
    return _registry


# 模块导入即自动注册解释器退出钩子。放在文件末尾，确保所有函数已定义。
# 为什么不做成"由使用方显式调用"：历史上正是因为每个调用方都要记得自己收尾，
# 才漏了下载弹窗那三套。默认开启、显式调用变成冗余，才是不会退化的写法。
install_atexit_guard()
