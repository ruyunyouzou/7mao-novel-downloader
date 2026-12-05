"""线程本地 Session 复用（统一下载链路的连接复用模型）。

背景：项目里 8 处下载链路各自手写一遍「``threading.local()`` + getattr/setattr
惰性建 Session」，样板重复且细节不一致——有的把 ``tls`` 挂在函数属性上
（``_image_session._tls``）、有的在闭包里、有的在类实例上。

统一模型（各链路已验证有效，这里只做收敛，不改语义）：

1. 每个工作线程独占一个 Session，复用 TCP/TLS 连接；
2. ``httpcloak`` / ``CloakSession`` **非线程安全**，绝不能跨线程共享——
   这正是必须用线程本地存储而非全局单例的原因；
3. Session 只在首次使用时构造，构造失败不缓存（下次重试仍可重建）。

**池的隔离边界**：不同工厂默认各自独立成池（以 factory 为键），
不会因为共用同一个模块级 ``threading.local()`` 而串味。

设计契约：``thread_session`` 对构造异常不缓存，调用方下次调用会重新尝试。
"""

from __future__ import annotations

import threading
import weakref
from typing import Any, Callable, Optional

# factory → 该工厂专属的 threading.local()；弱引用避免长生命周期持有工厂
_TLS_POOL: "weakref.WeakKeyDictionary[Any, threading.local]" = weakref.WeakKeyDictionary()
# WeakKeyDictionary 要求键可弱引用且可哈希；lambda / 函数 / 类都满足，
# 但 functools.partial、functools.lru_cache 包装等不一定，退回强引用表。
_TLS_POOL_STRONG: dict = {}
_POOL_LOCK = threading.Lock()


def _pool_for(factory: Callable[[], Any]) -> threading.local:
    """取 ``factory`` 专属的 thread-local 容器（跨线程安全地惰性创建）。"""
    try:
        tls = _TLS_POOL.get(factory)
        if tls is None:
            with _POOL_LOCK:
                tls = _TLS_POOL.get(factory)
                if tls is None:
                    tls = threading.local()
                    _TLS_POOL[factory] = tls
        return tls
    except TypeError:
        # factory 不可弱引用（partial / 带 __slots__ 的可调用对象等）
        with _POOL_LOCK:
            tls = _TLS_POOL_STRONG.get(factory)
            if tls is None:
                tls = threading.local()
                _TLS_POOL_STRONG[factory] = tls
        return tls


def thread_session(factory: Callable[[], Any],
                   holder: Optional[Any] = None,
                   attr: str = "session") -> Any:
    """取当前线程专属的 Session，不存在则用 ``factory`` 构造。

    :param factory: 无参工厂，返回该线程的 Session
    :param holder: 显式指定存放 ``threading.local()`` 的对象（需可写属性）；
        不传则按 ``factory`` 自动隔离成独立池——**这保证不同链路不会串味**
    :param attr: Session 挂在 ``threading.local()`` 上的属性名
    """
    if holder is None:
        tls = _pool_for(factory)
    else:
        tls = getattr(holder, "_tls", None)
        if tls is None:
            with _POOL_LOCK:
                tls = getattr(holder, "_tls", None)
                if tls is None:
                    tls = threading.local()
                    holder._tls = tls
    sess = getattr(tls, attr, None)
    if sess is None:
        sess = factory()
        # 构造成功后才缓存：构造抛异常时本次不写入，下次调用会重新尝试
        setattr(tls, attr, sess)
    return sess


class ThreadLocalSession:
    """面向对象的封装：每个实例一个独立的线程本地 Session 池。

    用于同一模块内需要多组互不干扰的 Session 池（例如图片链路与正文链路）。
    """

    __slots__ = ("_factory", "_tls", "_attr")

    def __init__(self, factory: Callable[[], Any], attr: str = "session") -> None:
        self._factory = factory
        self._attr = attr
        self._tls = threading.local()

    def get(self) -> Any:
        sess = getattr(self._tls, self._attr, None)
        if sess is None:
            sess = self._factory()
            setattr(self._tls, self._attr, sess)
        return sess

    def clear(self) -> None:
        """丢弃当前线程的 Session（下次 get 会重建）。"""
        if hasattr(self._tls, self._attr):
            delattr(self._tls, self._attr)
