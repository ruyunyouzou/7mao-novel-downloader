# -*- coding: utf-8 -*-
"""哔哩轻小说「下载提速」控制器（仅哔哩内核使用，其他书源零影响）。

设计约束
--------
- 单任务一个控制器实例，可在 GUI 主线程与下载线程之间安全共享；
- 三态：off（原速 4.0s）/ safe（提速，下限 1.5s）/ rage（狂暴，下限 0.5s）；
- 默认 off：限流器 gap 保持内核原值 4.0s，行为与未加本功能完全一致；
- 下载前开启：下载线程内做一次**小批量**本机容忍度探测，按结果决定 gap，
  safe 下限 1.5s（约 2.7 倍）、rage 下限 0.5s（实测并发安全），探测失败一律回退 4.0s；
- 下载中开启：**不再探测**，safe 直接套 1.5s、rage 直接套 0.5s，下一章立即生效；
- 一旦命中 429：立刻回退 4.0s 并全局冷却，保证最终下载成功（狂暴模式同样适用）；
- 撞 429 冷却结束后：连续成功会小步渐进恢复，最终爬回该档满速（狂暴 0.5s /
  提速 1.5s），不再有「撞一次就永久锁半速」的惩罚地板；恢复是渐进试探，
  不会瞬间冲回触发 429 的过激值，真又撞了会重新熔断回退。
- 本模块不发起任何请求，探测函数由下载线程注入，不碰 GUI。
"""
from __future__ import annotations

import threading
import time
from typing import Callable, List, Optional

#: 内核现行间隔：15 次/分钟 = 4.0 秒/次（关闭提速时保持此值）
DEFAULT_GAP = 4.0
#: 提速档下限：探测到安全才允许降到 1.5 秒/次
SAFE_GAP = 1.5
#: 狂暴档下限：实测「并发4 + gap 0.5s」零 429（单请求网络约 0.6s，
#: 实际约 3.6 次/秒）；0.25s 及以下会因并发突发触发风控，故 0.5s 是安全最快值
RAGE_GAP = 0.5
#: 命中 429 后的冷却秒数
COOLDOWN_SECONDS = 15.0

# 三态模式（存 task["speedup"] 的值）
MODE_OFF = "off"
MODE_SAFE = "safe"
MODE_RAGE = "rage"
_MODES = (MODE_OFF, MODE_SAFE, MODE_RAGE)

#: 各档探测梯度（由宽到严）与每档请求数。
#: 注意探测函数用单线程串行请求，所以梯度值比真实并发下载的下限更激进；
#: 真实下载的并发4会放大突发，因此 RAGE_GAP=0.5 才是并发场景的安全下限。
PROBE_GAPS = {
    MODE_SAFE: (2.0, 1.5),
    MODE_RAGE: (1.0, 0.6, 0.5),
}
PROBE_PER_GAP = 2


class BiliSpeedController:
    """线程安全的提速开关 + 动态限速控制器。

    与 ``BiliRateLimiter`` 的关系：控制器持有其引用，状态变化时通过
    ``set_gap()`` 改写限流器间隔；限流器每次 ``wait()`` 都会读到新值，
    因此下载中切换无需重启任务、不打断当前进度。
    """

    #: 连续成功多少次后尝试渐进恢复提速（撞 429 回退后）
    #: 每次成功降档系数见 note_success。4 次成功降一档 ×0.5：
    #: 从 4.0s 回退值约 12 章即可爬回该档满速（狂暴 0.5s / 提速 1.5s），
    #: 比原先 60 章快 5 倍，且回退仍到原速 4.0s + 15s 冷却，安全水位不变。
    RECOVER_AFTER = 4

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mode = MODE_OFF
        self._gap = DEFAULT_GAP
        self._limiter = None
        self._cooldown_until = 0.0
        self._probed = False
        self._success_streak = 0     # 连续成功计数（撞 429 清零）

    # ------------------------------------------------------------- GUI 侧

    @staticmethod
    def normalize_mode(value) -> str:
        """把存储值归一到三态（兼容旧版布尔值：True→safe、False→off）。"""
        if isinstance(value, bool):
            return MODE_SAFE if value else MODE_OFF
        text = str(value or "").strip().lower()
        return text if text in _MODES else MODE_OFF

    @staticmethod
    def next_mode(value) -> str:
        """按钮三态循环：off → safe → rage → off。"""
        cur = BiliSpeedController.normalize_mode(value)
        return _MODES[(_MODES.index(cur) + 1) % len(_MODES)]

    def set_enabled(self, enabled: bool, *, immediate: bool = False,
                    mode: Optional[str] = None) -> None:
        """开启/关闭提速（保留旧接口；新代码请用 set_mode）。

        :param enabled: 是否开启
        :param immediate: True 表示「下载中开启」——不再探测，直接套该档下限
        :param mode: 指定档位；None 时按 enabled 取 safe
        """
        target = self.normalize_mode(mode) if mode is not None else (
            MODE_SAFE if enabled else MODE_OFF)
        self.set_mode(target, immediate=immediate)

    def set_mode(self, mode: str, *, immediate: bool = False) -> None:
        """切换三态之一。

        :param mode: off / safe / rage
        :param immediate: True 表示「下载中切换」——不再探测，直接套该档下限
        """
        mode = self.normalize_mode(mode)
        with self._lock:
            changed = mode != self._mode
            self._mode = mode
            if changed:
                # 切换档位：清零连续成功计数，从该档重新起步
                self._success_streak = 0
            if mode == MODE_OFF:
                self._gap = DEFAULT_GAP
            elif immediate:
                self._gap = RAGE_GAP if mode == MODE_RAGE else SAFE_GAP
            else:
                # 下载前：先保持原速，真正下载时由 probe_and_enable 探测决定
                self._gap = DEFAULT_GAP
            self._apply_gap_locked()

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def enabled(self) -> bool:
        """是否处于任一提速档（供旧代码/插件判断用）。"""
        with self._lock:
            return self._mode != MODE_OFF

    @property
    def gap(self) -> float:
        with self._lock:
            return self._gap

    def probe_gaps(self) -> tuple:
        """当前档位的探测梯度（关/未识别时用空元组，不探测）。"""
        with self._lock:
            return PROBE_GAPS.get(self._mode, ())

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
                self._success_streak = 0
            self._apply_gap_locked()

    def probe_and_enable(self, probe_fn: Callable[[], Optional[float]]) -> float:
        """下载前探测本机容忍度并应用结果（幂等，一次下载只探一次）。

        ``probe_fn`` 在下载线程里执行并返回安全间隔；任何异常都按失败处理，
        回退到 4.0s，绝不因探测异常中断下载。
        """
        with self._lock:
            if self._mode == MODE_OFF or self._probed:
                return self._gap
            self._probed = True
            floor = RAGE_GAP if self._mode == MODE_RAGE else SAFE_GAP
        try:
            result = probe_fn()
        except Exception:  # noqa: BLE001 - 探测失败必须回退而不是阻断下载
            result = None
        gap = DEFAULT_GAP
        if result is not None:
            try:
                gap = max(floor, min(DEFAULT_GAP, float(result)))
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
            self._success_streak = 0
            self._apply_gap_locked()

    def note_success(self) -> None:
        """一次请求成功：连续成功后小步渐进恢复（撞 429 后的自适应回升）。

        撞 429 会立即回退 4.0s 并冷却；冷却结束后连续成功会小步把 gap
        往该档满速下调（狂暴 0.5s / 提速 1.5s），直到完全爬回满速。
        恢复是渐进试探（乘 0.5，每 4 次成功降一档），约 12 章即从 4.0s
        爬回满速；不瞬间冲回触发 429 的过激值，若又撞 429 则重新熔断
        回退。没有永久惩罚地板，撞过一次不会一直半速。
        """
        with self._lock:
            if self._mode == MODE_OFF:
                return
            if time.monotonic() < self._cooldown_until:
                return
            self._success_streak += 1
            if self._success_streak < self.RECOVER_AFTER:
                return
            self._success_streak = 0
            floor = RAGE_GAP if self._mode == MODE_RAGE else SAFE_GAP
            if self._gap > floor:
                # 降档（乘 0.5），约 12 章从 4.0s 爬回满速，不设惩罚地板
                self._gap = max(floor, self._gap * 0.5)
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
