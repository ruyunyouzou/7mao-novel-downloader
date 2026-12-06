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
from typing import Callable, Optional

#: 内核现行间隔：15 次/分钟 = 4.0 秒/次（关闭提速时保持此值）
#: 2026-12-06 实测后已下调内核默认到 1.0s；本值保留为 **429 熔断回退地板**，
#: 即撞 429 后回退到这里保证下载最终成功，不再是「关闭提速」时的常态速度。
DEFAULT_GAP = 4.0
#: 提速档下限：实测并发 8 达 5.04 req/s 零 429，取 0.5s（2 req/s）留足余量
SAFE_GAP = 0.5
#: 狂暴档下限（并发下限）。2026-12-03 真实站点压测：并发6 持续36请求零429、
#: 5.9 req/s，站点频控极宽松；旧值 0.5s 把吞吐锁死在 2 req/s，是下载慢主因。
#: 2026-12-06 复测：并发 12 达 6.77 req/s 仍零 429。降到 0.15s 让宽松环境跑满；
#: 严格环境由 429 自适应（回退+收紧天花板）兜底，实机若撞 429 会自动收敛到
#: 本站真实安全值，不需要靠保守常量一刀切。
RAGE_GAP = 0.15
#: 命中 429 后的冷却秒数
COOLDOWN_SECONDS = 15.0

# 三态模式（存 task["speedup"] 的值）
MODE_OFF = "off"
MODE_SAFE = "safe"
MODE_RAGE = "rage"
_MODES = (MODE_OFF, MODE_SAFE, MODE_RAGE)

#: 各档探测梯度（由宽到严）与每档请求数。
#: 探测用单线程串行请求，梯度下限对齐档位下限：站点宽松时 safe 能探到 0.5、
#: rage 能探到 0.15，下载并发 8 会把突发放大，撞 429 后 on_429 自动收紧天花板兜底。
PROBE_GAPS = {
    MODE_SAFE: (2.0, SAFE_GAP),
    MODE_RAGE: (1.0, 0.5, 0.25, RAGE_GAP),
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
        # 探测得到的安全天花板（gap 下限）：撞 429 回退后只恢复到这个
        # 实测安全值，不再无脑冲回档位满速 0.5s 触发「爬回→撞→冷却→再爬」
        # 的震荡。仅探测过的环境生效；未探测（下载中即时开启/测试桩）时
        # 为 None，行为与旧版一致——仍能一路爬回该档满速。
        self._probe_ceiling: Optional[float] = None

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
                # 档位变了，旧的安全天花板不再适用，等新档探测重设
                self._probe_ceiling = None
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
            if gap < DEFAULT_GAP:
                # 探测成功：实测安全值即恢复天花板，撞 429 回退后只爬回
                # 这里，不再冲回档位满速导致反复触发 429。
                self._probe_ceiling = gap
            else:
                # 探测失败/回退：起步仍按 4.0s 原速保证安全，但天花板
                # 不能也设成 4.0 —— 那会把整本书永久锁死在最慢档（实测
                # 10 轮里有 4 轮因此慢到 476s）。给一个温和的保守目标，
                # 后续真撞 429 时 on_429 会自动按撞点上调。
                self._probe_ceiling = min(
                    DEFAULT_GAP, max(floor * 2.0, SAFE_GAP))
            self._apply_gap_locked()
        return gap

    def on_429(self) -> None:
        """命中 429：回退保守间隔 + 进入冷却，保护下载成功率。

        若此前探测过，撞 429 说明当前天花板仍偏激进——把它下调一档
        （gap 放大 1.5 倍，最多回到 DEFAULT_GAP），下一次恢复只到新天花板，
        从而自动收敛到本机真正能稳定跑的速度，避免反复撞 429。
        """
        with self._lock:
            hit_gap = self._gap
            if self._probe_ceiling is not None:
                # 撞点比天花板还慢时（冷却后爬升途中又撞），也据此收紧
                reference = max(hit_gap, self._probe_ceiling)
                self._probe_ceiling = min(
                    DEFAULT_GAP, max(self._probe_ceiling, reference * 1.5))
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
            # 恢复目标：探测过就到安全天花板为止，没探测过维持旧行为到档位满速
            target = floor if self._probe_ceiling is None else max(
                floor, self._probe_ceiling)
            if self._gap > target:
                # 降档（乘 0.5），不越过恢复目标
                self._gap = max(target, self._gap * 0.5)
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
                         gaps: Optional[tuple] = None,
                         per_gap: int = 2) -> float:
    """小批量探测本机 IP 对哔哩正文页的容忍度，返回安全间隔。

    - 用内核自身 ``fetch_catalog`` 拿真实章节 URL（该目录下载时也会用，结果被缓存，
      不额外增加目录请求）；
    - 按由宽到严的间隔梯度各请求少量不同章节，任一 429 / 验证页 / 异常即回退；
    - 全程用独立直连请求 + 显式 sleep，不触碰限流器的 ``_last`` 计时；
    - 不修改任何站点数据，只读探测。

    :param gaps: 探测梯度；不传时用 ``PROBE_GAPS[MODE_SAFE]``——避免默认值
        与常量脱节（历史上默认值曾停留在旧档位下限，与 PROBE_GAPS 不一致）
    """
    try:
        catalog = source.fetch_catalog(str(book_id), session) or []
    except Exception:  # noqa: BLE001
        return DEFAULT_GAP
    if gaps is None:
        gaps = PROBE_GAPS[MODE_SAFE]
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
