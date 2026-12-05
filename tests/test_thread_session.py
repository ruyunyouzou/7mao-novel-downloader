"""线程本地 Session 复用的回归测试。

背景：项目里 8 处下载链路各自手写 ``threading.local()`` + 惰性建 Session，
样板重复且细节不一致。收敛到 ``gui.thread_session`` 后，这里锁定三条契约：

1. 同一线程内复用同一 Session（复用 TCP/TLS 连接）；
2. 不同线程互不共享（httpcloak / requests.Session 非线程安全）；
3. 工厂抛异常时不缓存，调用方下次调用会重新尝试。
"""

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import pytest  # noqa: E402

from gui.thread_session import ThreadLocalSession, thread_session  # noqa: E402


def test_reuses_within_same_thread():
    calls = []

    def factory():
        calls.append(1)
        return object()

    first = thread_session(factory)
    assert thread_session(factory) is first
    assert len(calls) == 1


def test_isolates_across_threads():
    calls = []

    def factory():
        calls.append(1)
        return object()

    got = {}

    def work(i):
        got[i] = thread_session(factory)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len({id(v) for v in got.values()}) == 4, "每个线程必须拿到独立 Session"
    assert len(calls) == 4


def test_factory_exception_is_not_cached():
    """工厂抛异常时不写入缓存——否则该线程后续请求会永久失败。"""
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return "session"

    with pytest.raises(RuntimeError):
        thread_session(flaky)
    assert thread_session(flaky) == "session"
    assert len(calls) == 2


def test_separate_factories_are_independent_by_default():
    """不同工厂默认各自成池——共用模块级 local 会导致链路间串味。"""
    def factory_a():
        return "A"

    def factory_b():
        return "B"

    assert thread_session(factory_a) == "A"
    assert thread_session(factory_b) == "B"


def test_explicit_holders_are_independent():
    """显式 holder 也互不干扰（holder 需可写属性）。"""
    class _Holder:
        pass

    holder_a, holder_b = _Holder(), _Holder()
    assert thread_session(object, holder=holder_a) is not thread_session(object, holder=holder_b)
    # 同一 holder 内复用
    assert thread_session(object, holder=holder_a) is thread_session(object, holder=holder_a)


def test_non_weakrefable_factory():
    """functools.partial 等不可弱引用的工厂也要能正常工作。"""
    import functools

    factory = functools.partial(dict, a=1)
    assert thread_session(factory) == {"a": 1}
    assert thread_session(factory) is thread_session(factory)


def test_thread_local_session_object():
    pool = ThreadLocalSession(object)
    first = pool.get()
    assert pool.get() is first
    pool.clear()
    assert pool.get() is not first


def test_thread_local_session_isolates_threads():
    pool = ThreadLocalSession(object)
    got = {}

    def work(i):
        got[i] = pool.get()

    threads = [threading.Thread(target=work, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(v) for v in got.values()}) == 3
