# -*- coding: utf-8 -*-
"""哔哩轻小说「下载提速」控制器（仅哔哩内核使用，其他书源零影响）。

设计约束
--------
- 单任务一个控制器实例，可在 GUI 主线程与下载线程之间安全共享；
- 默认关闭：限流器 gap 保持内核原值 4.0s，行为与未加本功能完全一致；
- 下载前开启：下载线程内做一次**小批量**本机容忍度探测，按结果决定 gap，
  下限 1.5s（保守档，约 2.7 倍），探测失败一律回退 4.0s；
- 下载中开启：**不再探测**，直接套用安全值 1.5s，下一章立即生效；
- 一旦命中 429：立刻回退 4.0s 并全局冷却，保证最终下载成功；
- 本模块不发起任何请求，探测函数由下载线程注入，不碰 GUI。
"""
from __future__ import annotations

import threading
import time
from typing import Callable, List, Optional

#: 内核现行间隔：15 次/分钟 = 4.0 秒/次（关闭提速时保持此值）
DEFAULT_GAP = 4.0
#: 保守档下限：探测到安全才允许降到 1.5 秒/次
SAFE_GAP = 1.5
#: 命中 429 后的冷却秒数
COOLDOWN_SECONDS = 15.0


class BiliSpeedController:
    """线程安全的提速开关 + 动态限速控制器。

    与 ``BiliRateLimiter`` 的关系：控制器持有其引用，状态变化时通过
    ``set_gap()`` 改写限流器间隔；限流器每次 ``wait()`` 都会读到新值，
    因此下载中切换无需重启任务、不打断当前进度。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._enabled = False
        self._gap = DEFAULT_GAP
        self._limiter = None
        self._cooldown_until = 0.0
        self._probed = False

    # ------------------------------------------------------------- GUI 侧

    def set_enabled(self, enabled: bool, *, immediate: bool = False) -> None:
        """开启/关闭提速。

        :param enabled: 是否开启
        :param immediate: True 表示「下载中开启」——不再探测，直接套安全值
        """
        with self._lock:
            self._enabled = bool(enabled)
            if self._enabled:
                self._gap = SAFE_GAP if immediate else DEFAULT_GAP
            else:
                self._gap = DEFAULT_GAP
            self._apply_gap_locked()

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def gap(self) -> float:
        with self._lock:
            return self._gap

    # ---------------------------------------------------------- 下载线程侧

    def attach_limiter(self, limiter, *, fresh_run: bool = False) -> None:
        """把本次下载创建的限流器接到控制器上。

        即使处于关闭状态也要挂载——这样「下载中开启」才有对象可改；
        关闭时 gap 为 4.0，与原逻辑逐次等价。
        """
        with self._lock:
            self._limiter = limiter
            if fresh_run:
                # 每次真正开始下载（含失败重试）都允许重新探测一次
                self._probed = False
            self._apply_gap_locked()

    def probe_and_enable(self, probe_fn: Callable[[], Optional[float]]) -> float:
        """下载前探测本机容忍度并应用结果（幂等，一次下载只探一次）。

        ``probe_fn`` 在下载线程里执行并返回安全间隔；任何异常都按失败处理，
        回退到 4.0s，绝不因探测异常中断下载。
        """
        with self._lock:
            if not self._enabled or self._probed:
                return self._gap
            self._probed = True
        try:
            result = probe_fn()
        except Exception:  # noqa: BLE001 - 探测失败必须回退而不是阻断下载
            result = None
        gap = DEFAULT_GAP
        if result is not None:
            try:
                gap = max(SAFE_GAP, min(DEFAULT_GAP, float(result)))
            except (TypeError, ValueError):
                gap = DEFAULT_GAP
        with self._lock:
            self._gap = gap
            self._apply_gap_locked()
        return gap

    def on_429(self) -> None:
        """命中 429：回退保守间隔 + 进入冷却，保护下载成功率。"""
        with self._lock:
            self._gap = DEFAULT_GAP
            self._cooldown_until = time.monotonic() + COOLDOWN_SECONDS
            self._apply_gap_locked()

    def wait_cooldown(self) -> None:
        """下载链路每次重试前调用：若处于 429 冷却期则等待剩余时间。"""
        with self._lock:
            remain = self._cooldown_until - time.monotonic()
        if remain > 0:
            time.sleep(remain)

    def _apply_gap_locked(self) -> None:
        if self._limiter is None:
            return
        try:
            self._limiter.set_gap(self._gap)
        except Exception:  # noqa: BLE001 - 控制器异常绝不影响下载
            pass


def probe_bili_tolerance(source, session, book_id, *,
                         gaps: tuple = (2.0, 1.5), per_gap: int = 2) -> float:
    """小批量探测本机 IP 对哔哩正文页的容忍度，返回安全间隔。

    - 用内核自身 ``fetch_catalog`` 拿真实章节 URL（该目录下载时也会用，结果被缓存，
      不额外增加目录请求）；
    - 按由宽到严的间隔梯度各请求少量不同章节，任一 429 / 验证页 / 异常即回退；
    - 全程用独立直连请求 + 显式 sleep，不触碰限流器的 ``_last`` 计时；
    - 不修改任何站点数据，只读探测。
    """
    try:
        catalog = source.fetch_catalog(str(book_id), session) or []
    except Exception:  # noqa: BLE001
        return DEFAULT_GAP
    urls = [str(c.get("url") or "") for c in catalog]
    urls = [u for u in urls if u.startswith("http")]
    need = len(gaps) * per_gap
    if len(urls) < need:
        return DEFAULT_GAP

    safe = DEFAULT_GAP
    idx = 0
    for gap in gaps:
        passed = True
        for _ in range(per_gap):
            url = urls[idx]
            idx += 1
            try:
                resp = session.get(url, timeout=12)
                head = resp.text[:300].lower()
                if resp.status_code == 429 or "验证" in head or "captcha" in head:
                    passed = False
                    break
                resp.raise_for_status()
            except Exception:  # noqa: BLE001 - 任何异常都视为不可提速
                passed = False
                break
            time.sleep(gap)
        if not passed:
            break
        safe = float(gap)
    return safe
