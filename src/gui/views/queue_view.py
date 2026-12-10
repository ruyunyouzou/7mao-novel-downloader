"""
任务队列标签页：管理下载任务，支持并发、暂停/继续、取消、重试。

界面（B2 任务卡片流）：
- 每张任务一张卡片，卡片左侧是「书名首字」封面位（不加国徽），
  其余每一项信息（格式 / 状态 / 进度 / 章节 / 耗时 / 时间）前都带一个国徽。
- 信息行整体右对齐，进度条与信息行之间有一条细分隔线。

设计：
- 队列视图持有 DataStore 引用，任务描述持久化到 queue.json。
- 运行时任务对象（含 QThread）保存在内存字典 self._runners。
- 调度器按 max_concurrent 限制并发，从 waiting 状态的任务中自动启动。
- 主线程通过信号与视图交互，线程安全。
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Optional

from PySide6.QtCore import (
    Qt, Signal, QTimer, QRectF, QPropertyAnimation, QEasingCurve,
    Property,
)
from PySide6.QtGui import QColor, QPainter, QLinearGradient
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QScrollArea, QFrame, QLabel,
    QPushButton, QSpinBox, QStackedWidget, QMenu, QMessageBox, QSizePolicy,
    QApplication,
)


def _repolish(widget) -> None:
    """重设控件样式（属性选择器 volState/expanded 变化后触发）。

    用应用级 style 长期存活对象，避免 ``widget.style()`` 返回临时对象在
    PySide6 下高频 polish 触发引用计数错误（离屏高频刷新时实测可复现）。
    """
    app = QApplication.instance()
    style = app.style() if app is not None else None
    if style is None:
        return
    try:
        style.unpolish(widget)
        style.polish(widget)
    except Exception:  # noqa: BLE001
        pass

from ..datastore import DataStore
from ..i18n import tr
from ..plugin.base import DownloadResult
from ..workers import DownloadWorker
from ..style import ACCENT, TEXT_DIM, BG_INPUT
from .. import render_quality
from ..widgets import apply_nation_icon, nation_icon, nation_pixmap, goto_search_page
from ._card_base import _CardBase


# 状态值 -> i18n key（展示时经 tr() 翻译）
STATUS_TEXT = {
    "waiting": "queue.status.waiting",
    "downloading": "queue.status.downloading",
    "paused": "queue.status.paused",
    "done": "queue.status.done",
    "failed": "queue.status.failed",
    "cancelled": "queue.status.cancelled",
    "interrupted": "queue.status.interrupted",
}


# 状态 → (圆点颜色, 文字色)；浅色主题下也能看清
_STATUS_STYLE = {
    "done": ("#66bb6a", "#2e7d32"),
    "failed": ("#ef5350", "#c62828"),
    "downloading": ("#42a5f5", "#1565c0"),
    "cancelled": ("#9e9e9e", "#757575"),
    "paused": ("#ffb74d", "#e65100"),
    "waiting": ("#bdbdbd", "#777777"),
    "interrupted": ("#8d6e63", "#6d4c41"),
}

#: 哔哩轻小说书源集合：下载默认启用最优提速策略（探测 + 安全天花板）
_BILI_SOURCES = frozenset(("bilinovel", "bili", "linovelib", "哔哩轻小说"))


def _chapter_text(message: str) -> str:
    """从下载消息里摘出章节进度，摘不到则显示简短消息。"""
    text = str(message or "")
    m = re.search(r"(\d+\s*/\s*\d+\s*章|\d+\s*章)", text)
    if m:
        return m.group(1)
    return text[:18] if text else "—"


class GlowProgressBar(QWidget):
    """圆滑高亮进度条：胶囊轨道 + 主题色渐变填充 + 柔光外发光 +
    顶部高光细带 + 斜向流光循环扫过（仅进行中时跑）+ 数值平滑过渡。

    对外保留 setValue / value 接口，可原位替换 QProgressBar。
    颜色通过 apply_colors() 从当前主题色重取，深浅主题自适应。
    """

    def __init__(self, accent: str = ACCENT, dark: bool = True, parent=None,
                 height: int = 11) -> None:
        super().__init__(parent)
        self._value = 0.0
        self._display = 0.0          # 动画显示值
        self._accent = QColor(accent)
        self._dark = dark
        self._flowing = False        # 是否进行中（决定是否跑流光）
        self._phase = 0.0            # 流光相位 0..1

        self.setFixedHeight(height)  # 主进度条 11px；分卷小条传 6px
        self.setMinimumWidth(40)

        # 数值平滑过渡动画
        self._anim = QPropertyAnimation(self, b"displayValue", self)
        self._anim.setDuration(360)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)

        # 流光相位动画：0→1 循环，仅 downloading 时启动
        self._flow = QPropertyAnimation(self, b"flowPhase", self)
        self._flow.setDuration(1400)
        self._flow.setStartValue(0.0)
        self._flow.setEndValue(1.0)
        self._flow.setLoopCount(-1)

    # ---- Qt 属性（供动画驱动）----
    def getDisplayValue(self) -> float:
        return self._display

    def setDisplayValue(self, v: float) -> None:
        self._display = float(v)
        self.update()

    displayValue = Property(float, getDisplayValue, setDisplayValue)

    def getFlowPhase(self) -> float:
        return self._phase

    def setFlowPhase(self, v: float) -> None:
        self._phase = float(v)
        self.update()

    flowPhase = Property(float, getFlowPhase, setFlowPhase)

    # ---- 对外接口 ----
    def setMaximum(self, _maximum: int) -> None:
        pass  # 固定按 0..100，保留接口兼容

    def maximum(self) -> int:
        return 100

    def setValue(self, value: int) -> None:
        v = max(0.0, min(100.0, float(value)))
        if abs(v - self._value) < 0.01:
            return
        self._value = v
        self._anim.stop()
        self._anim.setStartValue(self._display)
        self._anim.setEndValue(v)
        self._anim.start()

    def value(self) -> int:
        return int(round(self._value))

    def setFlowing(self, flowing: bool) -> None:
        """进行中时启动流光动画；完成/暂停停止以省资源。"""
        if flowing == self._flowing:
            return
        self._flowing = flowing
        if flowing:
            if self._flow.state() != QPropertyAnimation.Running:
                self._flow.start()
        else:
            self._flow.stop()
            self.update()

    def apply_colors(self, accent: str, dark: bool) -> None:
        self._accent = QColor(accent)
        self._dark = dark
        self.update()

    # ---- 绘制 ----
    def paintEvent(self, _ev) -> None:
        w, h = self.width(), self.height()
        if w < 8 or h < 5:
            return
        p = QPainter(self)
        render_quality.apply_painter(p)
        p.setPen(Qt.NoPen)
        r = QRectF(0.5, 0.5, w - 1, h - 1)
        rad = h / 2.0
        base = self._accent

        # 轨道：深色用略亮的灰紫、浅色用浅灰，两端全圆角
        if self._dark:
            track_top = QColor(BG_INPUT).darker(112)
            track_bot = QColor(BG_INPUT).lighter(120)
        else:
            track_top = QColor("#eceaf2")
            track_bot = QColor("#f6f5f9")
        track = QLinearGradient(0, 0, 0, h)
        track.setColorAt(0.0, track_top)
        track.setColorAt(1.0, track_bot)
        p.setBrush(track)
        p.drawRoundedRect(r, rad, rad)

        ratio = self._display / 100.0
        if ratio <= 0.001:
            return
        fw = (w - 1) * ratio
        fr = QRectF(0.5, 0.5, fw, h - 1)

        # 柔光外发光：半透明主题色铺底、略大一圈
        glow = QColor(base)
        glow.setAlpha(80)
        p.setBrush(glow)
        p.drawRoundedRect(fr.adjusted(-1.5, -1.5, 1.5, 1.5), rad + 1, rad + 1)

        # 填充：横向三段渐变，胶囊圆头
        fill = QLinearGradient(0, 0, max(fw, 1), 0)
        fill.setColorAt(0.0, QColor(base).darker(116))
        fill.setColorAt(0.5, base)
        fill.setColorAt(1.0, QColor(base).lighter(118))
        p.setBrush(fill)
        p.drawRoundedRect(fr, rad, rad)

        # 顶部高光细带：沿填充上半部一条半透明白色带
        hi = QLinearGradient(0, 0, 0, h * 0.6)
        hi.setColorAt(0.0, QColor(255, 255, 255, 120))
        hi.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(hi)
        p.drawRoundedRect(
            QRectF(fr.x() + 1, fr.y() + 1, max(fw - 2, 1), h * 0.55),
            rad, rad)

        # 流光扫过：斜向白色高光块，随相位在填充区内移动（仅进行中）
        if self._flowing and fw > 12:
            span = max(28.0, fw * 0.35)
            x = -span + (fw + span) * self._phase
            beam = QLinearGradient(x, 0, x + span, 0)
            beam.setColorAt(0.0, QColor(255, 255, 255, 0))
            beam.setColorAt(0.5, QColor(255, 255, 255, 85))
            beam.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setBrush(beam)
            p.drawRoundedRect(
                QRectF(max(fr.x(), 0.5), fr.y() + 1,
                       min(x + span, fw) - max(fr.x(), 0.5), h - 2),
                rad, rad)


class TaskCard(_CardBase):
    """B2 任务卡片。封面位不用国徽，其余每项信息前带一个国徽。"""

    CARD_OBJECT = "queueTaskCard"
    COVER_OBJECT = "queueCover"
    TITLE_OBJECT = "queueCardTitle"
    LINE_OBJECT = "queueCardLine"
    META_OBJECT = "queueMetaText"
    PILL_OBJECT = "queueStatusPill"
    STATUS_OBJECT = "queueStatusText"

    def __init__(self, view, parent=None) -> None:
        super().__init__(view, "", parent)

    def _build_fields(self) -> None:
        # 标签行：格式
        self.fmt = self._chip(self.tags)
        self._add_tag(self.fmt)
        self._finish_tags()

        # 卡片中部：进度条（前面带国徽）+ 百分比
        prog = QHBoxLayout()
        prog.setSpacing(7)
        self.prog_icon = QLabel()
        self.prog_icon.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        accent, dark = self.view._bar_colors()
        self.prog_bar = GlowProgressBar(accent, dark)
        self.pct = QLabel()
        self.pct.setObjectName("queuePct")
        self.pct.setFixedWidth(40)
        self.pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        prog.addWidget(self.prog_icon)
        prog.addWidget(self.prog_bar, 1)
        prog.addWidget(self.pct)
        self.body.addLayout(prog)

        # 方案A：分卷导出实时摘要（仅在有逐卷明细时显示），主进度条下方一眼可见
        self.vol_live = QLabel()
        self.vol_live.setObjectName("queueVolLive")
        self.vol_live.setWordWrap(True)
        self.vol_live.setVisible(False)
        self.body.addWidget(self.vol_live)

        # 右对齐元信息行：章节 / 耗时 / 时间
        self.chapter = self._chip(self.meta)
        self.elapsed = self._chip(self.meta)
        self.time = self._chip(self.meta)

        # 分卷导出：可收缩的逐卷进度区（仅 extra.volumes_progress 存在时显示）。
        self._vol_expanded = False
        self._vol_rows: list = []
        self._build_volume_area()

    def _build_volume_area(self) -> None:
        """构造逐卷进度区：独立的展开箭头按钮（防误触）+ 每卷小进度条列表。"""
        # 展开/收起按钮：只有它连接 toggle，卡片其他区域点击仍是选中，防误触
        self.vol_toggle = QPushButton()
        self.vol_toggle.setObjectName("queueVolToggle")
        self.vol_toggle.setCursor(Qt.PointingHandCursor)
        self.vol_toggle.setVisible(False)
        self.vol_toggle.clicked.connect(self._toggle_volume_area)
        self.body.addWidget(self.vol_toggle)

        self.vol_area = QWidget()
        self.vol_area.setObjectName("queueVolArea")
        self.vol_area.setVisible(False)
        vol_root = QVBoxLayout(self.vol_area)
        vol_root.setContentsMargins(2, 6, 2, 2)
        vol_root.setSpacing(6)
        self.vol_summary = QLabel()
        self.vol_summary.setObjectName("queueVolSummary")
        vol_root.addWidget(self.vol_summary)
        self.vol_rows_box = QVBoxLayout()
        self.vol_rows_box.setContentsMargins(0, 0, 0, 0)
        self.vol_rows_box.setSpacing(5)
        vol_root.addLayout(self.vol_rows_box)
        self.body.addWidget(self.vol_area)

    def _toggle_volume_area(self) -> None:
        """仅由展开箭头触发（防误触：卡片其他区域点击不会展开）。"""
        self._vol_expanded = not self._vol_expanded
        self.vol_area.setVisible(self._vol_expanded and bool(self._vol_rows))
        self.vol_toggle.setText(
            "收起分卷进度  ▲" if self._vol_expanded else "▼ 展开查看每卷进度 ▼"
        )
        self.vol_toggle.setProperty("expanded", self._vol_expanded)
        _repolish(self.vol_toggle)
        # 展开态才让进行中的小进度条跑流光，收起即停止省资源
        for row in self._vol_rows:
            parts = getattr(row, "_parts", {})
            bar = parts.get("bar")
            if bar is not None:
                bar.setFlowing(self._vol_expanded and 0 < bar._value < 100)

    def _make_vol_row(self):
        """构造一行分卷进度：序号 + 卷名 + 小进度条 + 百分比 + 状态。"""
        row = QWidget()
        lay = QHBoxLayout(row)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        idx_lbl = QLabel()
        idx_lbl.setObjectName("queueVolIdx")
        idx_lbl.setFixedWidth(26)
        idx_lbl.setAlignment(Qt.AlignCenter)
        name_lbl = QLabel()
        name_lbl.setObjectName("queueVolName")
        name_lbl.setFixedWidth(150)
        name_lbl.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        bar = GlowProgressBar(height=6)
        accent, dark = self.view._bar_colors()
        bar.apply_colors(accent, dark)
        pct_lbl = QLabel()
        pct_lbl.setObjectName("queueVolPct")
        pct_lbl.setFixedWidth(40)
        pct_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        state_lbl = QLabel()
        state_lbl.setObjectName("queueVolState")
        state_lbl.setFixedWidth(48)
        state_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        for w in (idx_lbl, name_lbl, bar, pct_lbl, state_lbl):
            lay.addWidget(w)
        row._parts = {  # type: ignore[attr-defined]
            "idx": idx_lbl, "name": name_lbl, "bar": bar,
            "pct": pct_lbl, "state": state_lbl,
            "_last_status": None, "_last_pct": None, "_last_name": None,
            "_last_colors": None,
        }
        return row

    def _fill_volume_area(self, vps: list) -> None:
        """用每卷明细填充展开区（复用行控件，避免频繁重建）。"""
        n = len(vps)
        while len(self._vol_rows) < n:
            row = self._make_vol_row()
            self.vol_rows_box.addWidget(row)
            self._vol_rows.append(row)
        for i, row in enumerate(self._vol_rows):
            row.setVisible(i < n)
        done = 0
        accent, dark = self.view._bar_colors()
        for i, v in enumerate(vps):
            if i >= len(self._vol_rows):
                break
            p = self._vol_rows[i]._parts  # type: ignore[attr-defined]
            status = str(v.get("status") or "waiting")
            pct = int(v.get("progress", 0) or 0)
            if status == "done":
                pct = 100
                done += 1
            name = str(v.get("name") or f"第{i + 1}卷")
            chap = int(v.get("chapters", 0) or 0)
            # 只在真正变化时改控件：进度条 setValue 内部有动画，重复设同一值
            # 会反复重启动画；样式 polish 一次代价高，仅在状态切换时做。
            status_changed = p["_last_status"] != status
            if p["_last_pct"] != pct:
                p["_last_pct"] = pct
                p["bar"].setValue(pct)
                p["pct"].setText(f"{pct}%" if status != "waiting" else "—")
            if p["_last_name"] != name:
                p["_last_name"] = name
                p["name"].setText(f"{name}（{chap}章）" if chap else name)
                p["name"].setToolTip(name)
            if p["_last_colors"] != (accent, dark):
                p["_last_colors"] = (accent, dark)
                p["bar"].apply_colors(accent, dark)
            if status_changed:
                p["_last_status"] = status
                p["idx"].setText("✓" if status == "done" else str(i + 1))
                state_text = {"done": "完成", "downloading": "下载中",
                              "waiting": "等待中", "failed": "失败"}.get(status, status)
                p["state"].setText(state_text)
                for w in (p["idx"], p["pct"], p["state"]):
                    w.setProperty("volState", status)
                    _repolish(w)
            p["bar"].setFlowing(status == "downloading" and self._vol_expanded)
        self.vol_summary.setText(f"分卷进度 · {done}/{n} 卷完成")

    def update_data(self, task: Dict[str, Any], selected: bool = False) -> None:
        # 签名缓存：数据没变就整段跳过，避免重复 setPixmap/setStyleSheet
        # 触发 PySide6 none_dealloc（实测同批卡片重复 update 数次即崩）。
        # 队列每次下载进度回调、筛选、刷新都会遍历所有卡片；把展示相关字段
        # 全纳入签名，任一变化仍会正常更新。
        try:
            vps_sig = tuple(
                (str(v.get("status") or ""), v.get("progress"), str(v.get("name") or ""))
                for v in ((task.get("extra") or {}).get("volumes_progress") or [])
            )
        except Exception:  # noqa: BLE001
            vps_sig = ()
        elapsed_sig = task.get("elapsed", "")
        if task.get("status") == "downloading" and task.get("start_ts"):
            elapsed_sig = round(time.time() - task["start_ts"], 1)
        sig = (
            task.get("id"), task.get("status"), task.get("format"),
            task.get("progress"), task.get("message"), elapsed_sig,
            task.get("created_at"), task.get("file_path"), selected, vps_sig,
            str(task.get("book", {}) or {}),
        )
        if getattr(self, "_data_sig", None) == sig:
            return
        self._data_sig = sig  # type: ignore[attr-defined]

        self.item_id = task.get("id", "")
        status = task.get("status", "waiting")
        book = task.get("book", {}) or {}
        title = book.get("title", "未知")
        cover_url = str(book.get("cover", "") or "")
        local_cover_path = ""

        # 番茄「官方信息修正」覆盖表：下载对话框里改过的书名/封面要同步反映到
        # 队列卡片（用户改了封面但队列仍是旧图，就是因为这里只读 book 里的旧 Web 数据）。
        # 纯展示层读取，惰性导入 + 失败兜底，绝不影响无覆盖的书或下载逻辑。
        try:
            if str(book.get("source", "") or "") == "fanqie":
                from ..fanqie_core.meta_override import get_override
                ov = get_override(str(book.get("id", "") or ""))
                if ov:
                    if ov.get("title"):
                        title = ov["title"]
                    if ov.get("cover_path"):
                        local_cover_path = ov["cover_path"]
                    elif ov.get("cover_url"):
                        cover_url = ov["cover_url"]
        except Exception:  # noqa: BLE001
            pass

        self._set_title(title)
        # 封面优先级：官方本地原图 > 本地产物 file_path > 封面网址
        cover_source = local_cover_path or str(task.get("file_path", "") or "")
        self._set_cover(title, cover_source, "" if local_cover_path else cover_url)

        self.fmt.set_icon(self.nations["fmt"])
        self.fmt.set_text(str(task.get("format", "txt")).upper())

        status_text = tr(STATUS_TEXT[status]) if status in STATUS_TEXT else status
        dot_color, text_color = _STATUS_STYLE.get(status, ("#9e9e9e", "#777777"))
        self._apply_status(status_text, dot_color, text_color, self.nations["status"])

        progress = int(task.get("progress", 0) or 0)
        self.prog_icon.setPixmap(
            nation_pixmap(self.nations["progress"], ACCENT, self.ICON_SIZE))
        accent, dark = self.view._bar_colors()
        self.prog_bar.apply_colors(accent, dark)
        self.prog_bar.setValue(progress)
        # 仅下载中跑流光动效；完成/失败/暂停静止，省资源
        self.prog_bar.setFlowing(status == "downloading")
        self.pct.setText(f"{progress}%")

        elapsed = task.get("elapsed", "")
        if status == "downloading" and task.get("start_ts"):
            elapsed = round(time.time() - task["start_ts"], 1)

        self.chapter.set_icon(self.nations["chapter"])
        self.chapter.set_text(_chapter_text(task.get("message", "")),
                              str(task.get("message", "")))

        self.elapsed.set_icon(self.nations["elapsed"])
        self.elapsed.set_text(f"{tr('queue.col.elapsed')} {elapsed}s")

        self.time.set_icon(self.nations["time"])
        self.time.set_text(str(task.get("created_at", ""))[:16])

        # 分卷导出：仅当任务带 volumes_progress 明细时显示可收缩区。
        # 纯展示层，数据来自下载任务已写好的 extra，绝不影响下载主流程。
        try:
            vps = list((task.get("extra") or {}).get("volumes_progress") or [])
        except Exception:  # noqa: BLE001 - 展示异常绝不影响下载
            vps = []
        self.update_volumes(vps, str(status))

        self.set_selected(selected)

    def update_progress(self, progress: int) -> None:
        """只更新进度条与百分比，供高频进度回调避免整页刷新。

        分卷导出时进度回调可达每秒数十次，原实现每次都走 QueueView.refresh()
        重建全部卡片的分卷区与底部面板，是队列页卡顿的主因。进度回调只可能
        改变这两个控件，局部更新即可，终态仍由 refresh() 全量同步。
        """
        self.prog_bar.setValue(progress)
        self.pct.setText(f"{progress}%")

    def update_volumes(self, vps: list, status: str) -> None:
        """只更新本卡片的分卷展示区（逐卷明细 + 摘要），不触碰其它卡片。"""
        has_vols = bool(vps)
        self.vol_live.setVisible(has_vols)
        self.vol_toggle.setVisible(has_vols)
        if not has_vols:
            self.vol_area.setVisible(False)
            return
        self._fill_volume_area(vps)
        # 注意：逐卷区始终保持默认折叠，仅点独立箭头才展开（防误触红线，绝不自动弹开）。
        # 进行中的进度通过下方 vol_live 醒目摘要 + 队列底部常驻面板呈现，无需展开卡片。
        # 方案A：主进度条下方醒目实时摘要
        done = sum(1 for v in vps if str(v.get("status") or "") == "done")
        total = len(vps)
        running = next(
            (i + 1 for i, v in enumerate(vps)
             if str(v.get("status") or "") == "downloading"), None)
        if status == "downloading" and running:
            self.vol_live.setText(f"📂 正在导出第 {running}/{total} 卷 · 已完成 {done} 卷")
        elif status == "done":
            self.vol_live.setText(f"📂 {total} 卷已全部导出完成")
        else:
            self.vol_live.setText(f"📂 分卷导出 · 共 {total} 卷 · 已完成 {done} 卷")
        self.vol_area.setVisible(self._vol_expanded)


class QueueView(QWidget):
    """任务队列视图。"""

    # 一屏最多建多少张卡片：实测 2000 个任务一次性建卡要 3.7 秒（主线程
    # 冻结 → Windows「未响应」），分批渲染首次只建一页，其余点「加载更多」。
    PAGE_SIZE = 100

    task_finished = Signal(dict)   # 任务完成时通知主窗口（传任务 dict）

    def __init__(self, store: DataStore, get_downloader, parent=None) -> None:
        super().__init__(parent)
        self.store = store
        self.get_downloader = get_downloader  # 可调用，返回 DownloaderBase 或 None
        self._runners: Dict[str, DownloadWorker] = {}
        self._cards: Dict[str, TaskCard] = {}
        self._visible_limit = self.PAGE_SIZE  # 当前渲染到第几条（分批加载）
        # 哔哩专用：任务级提速控制器（仅内存，不写盘，不进 task 字典）
        self._speed_controllers: Dict[str, Any] = {}
        self._selected_id = ""
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._schedule)
        self._timer.start(300)
        self.refresh()

    def _bar_colors(self):
        """返回进度条当前 (主题色, 是否深色)。主题色取自持久化设置。"""
        try:
            from ..style import accent_color
            key = str(self.store.settings_get("accent_color", "purple") or "purple")
            accent = accent_color(key)
        except Exception:  # noqa: BLE001
            accent = ACCENT
        dark = True
        win = self.window()
        if win is not None and hasattr(win, "_dark_theme"):
            dark = bool(win._dark_theme)
        else:
            # 兜底：按调色板窗口色亮度判断，避免嵌入式容器无属性时误判
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is not None:
                dark = app.palette().window().color().lightness() < 128
        return accent, dark

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)

        # ---- 顶部工具条：并发数卡片 + 操作按钮（带国徽 / 危险色）----
        bar = QHBoxLayout()
        bar.setSpacing(8)

        card = QFrame()
        card.setObjectName("queueConcurrentCard")
        cc = QHBoxLayout(card)
        cc.setContentsMargins(6, 2, 6, 2)
        cc.setSpacing(6)
        self.concurrent_label = QLabel(tr("queue.concurrent"))
        self.concurrent_label.setStyleSheet(f"color: {TEXT_DIM};")
        cc.addWidget(self.concurrent_label)
        self.concurrent_spin = QSpinBox()
        self.concurrent_spin.setRange(1, 8)
        # 并发数是队列的核心设置，用户调过之后必须记住：旧实现每次都从 3
        # 重新开始，重启后"调到 8 又变回 3"，看起来像设置没生效。
        try:
            _cur_conc = int(self.store.settings_get("queue_concurrent", 3) or 3)
        except (TypeError, ValueError):
            _cur_conc = 3
        self.concurrent_spin.setValue(max(1, min(8, _cur_conc)))
        self.concurrent_spin.valueChanged.connect(
            lambda v: self.store.settings_set("queue_concurrent", int(v)))
        cc.addWidget(self.concurrent_spin)
        bar.addWidget(card)

        bar.addStretch()

        # (属性名, 文案 key, 国徽, 是否危险按钮, 回调)
        btn_specs = [
            ("btn_pause", "queue.pause", "snezhnaya", False, self.pause_selected),
            ("btn_resume", "queue.resume", "mondstadt", False, self.resume_selected),
            ("btn_cancel", "queue.cancel", "inazuma", True, self.cancel_selected),
            ("btn_retry", "queue.retry", "liyue", False, self.retry_selected),
            ("btn_clear", "queue.clear_done", "sumeru", True, self.clear_finished),
            ("btn_remove", "queue.remove", "fontaine", True, self.remove_selected),
            ("btn_clear_unfinished", "queue.clear_unfinished", "natlan", True, self.clear_unfinished),
        ]
        for attr, key, nation, danger, cb in btn_specs:
            b = QPushButton(tr(key))
            b.setObjectName("queueDanger" if danger else "queueAction")
            b.setProperty("danger", "true" if danger else "false")
            apply_nation_icon(b, nation, ACCENT, 15)
            b.clicked.connect(cb)
            setattr(self, attr, b)
            bar.addWidget(b)

        layout.addLayout(bar)

        # ---- 卡片流 / 空状态 堆叠 ----
        self.card_area = QScrollArea()
        self.card_area.setObjectName("queueCardArea")
        self.card_area.setWidgetResizable(True)
        self.card_area.setFrameShape(QFrame.NoFrame)
        self.card_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.card_list = QWidget()
        self.card_list.setObjectName("queueCardList")
        self.card_layout = QVBoxLayout(self.card_list)
        self.card_layout.setContentsMargins(0, 0, 4, 0)
        self.card_layout.setSpacing(9)
        self.card_layout.addStretch(1)
        self.card_area.setWidget(self.card_list)

        # 空状态引导
        self.empty_widget = QWidget()
        ev = QVBoxLayout(self.empty_widget)
        ev.setAlignment(Qt.AlignCenter)
        ev.setSpacing(8)
        em = QLabel()
        em.setPixmap(nation_icon("mondstadt", ACCENT, 52).pixmap(52, 52))
        em.setAlignment(Qt.AlignCenter)
        ev.addWidget(em)
        self.empty_title = QLabel(tr("queue.empty_title"))
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_title.setStyleSheet("font-size:16px; font-weight:bold;")
        ev.addWidget(self.empty_title)
        self.empty_hint = QLabel(tr("queue.empty_hint"))
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setStyleSheet(f"color: {TEXT_DIM}; font-size:12px;")
        ev.addWidget(self.empty_hint)
        self.btn_go_search = QPushButton(tr("queue.go_search"))
        self.btn_go_search.setObjectName("queueGoSearch")
        self.btn_go_search.setStyleSheet(
            f"QPushButton#queueGoSearch {{ color: {ACCENT}; border: 1px solid {ACCENT}; "
            f"border-radius: 14px; padding: 5px 18px; background: transparent; }}")
        self.btn_go_search.clicked.connect(self._go_search)
        ev.addWidget(self.btn_go_search, 0, Qt.AlignCenter)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.card_area)
        self.stack.addWidget(self.empty_widget)
        layout.addWidget(self.stack, 1)

        # 方案B：队列底部常驻分卷进度面板（一眼看全所有卷，纯展示）
        self._build_volume_panel(layout)

        self.count_label = QLabel()
        layout.addWidget(self.count_label)
        # 分批加载：任务多时只渲染前 N 张卡片，点这里再追加一页
        self.btn_more = QPushButton(tr("queue.load_more", n=0))
        self.btn_more.setObjectName("queueAction")
        self.btn_more.clicked.connect(self._load_more)
        self.btn_more.setVisible(False)
        layout.addWidget(self.btn_more)

    def _load_more(self) -> None:
        """追加下一页任务卡片（已有卡片复用 + 签名缓存挡住重复 update）。"""
        self._visible_limit += self.PAGE_SIZE
        self.refresh()

    def _build_volume_panel(self, parent_layout) -> None:
        """构造底部常驻分卷进度面板：标题行（折叠/翻页）+ 每卷进度网格。

        无分卷任务时整体隐藏。卷数可能远大于一屏（实测有 38 卷），因此采用
        分页展示：每页固定 VOL_PANEL_PAGE_SIZE 卷，通过上一页/下一页翻看全部；
        标题行右侧的折叠按钮可收起网格，只留一行标题。网格控件始终复用，
        不随翻页/刷新重建，延续防卡顿设计。
        """
        self.VOL_PANEL_PAGE_SIZE = 12
        self._vol_panel_page = 0
        self._vol_panel_page_count = 1
        self._vol_panel_total = 0
        self._vol_panel_collapsed = False

        self.vol_panel = QFrame()
        self.vol_panel.setObjectName("queueVolPanel")
        self.vol_panel.setVisible(False)
        vp_root = QVBoxLayout(self.vol_panel)
        vp_root.setContentsMargins(8, 6, 8, 6)
        vp_root.setSpacing(5)

        # ---- 标题行：标题 | 上一页 | 页码 | 下一页 | 折叠 ----
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self.vol_panel_title = QLabel()
        self.vol_panel_title.setObjectName("queueVolPanelTitle")
        title_row.addWidget(self.vol_panel_title, 1)

        self.vol_page_prev = QPushButton(tr("queue.vol_prev_short"))
        self.vol_page_prev.setObjectName("queueVolPageBtn")
        self.vol_page_prev.setToolTip(tr("queue.vol_prev"))
        self.vol_page_prev.setStyleSheet("padding: 0px 6px; font-size: 10px;")
        self.vol_page_label = QLabel("1/1")
        self.vol_page_label.setObjectName("queueVolPanelPage")
        self.vol_page_label.setAlignment(Qt.AlignCenter)
        self.vol_page_label.setMinimumWidth(40)
        self.vol_page_next = QPushButton(tr("queue.vol_next_short"))
        self.vol_page_next.setObjectName("queueVolPageBtn")
        self.vol_page_next.setToolTip(tr("queue.vol_next"))
        self.vol_page_next.setStyleSheet("padding: 0px 6px; font-size: 10px;")
        for btn in (self.vol_page_prev, self.vol_page_next):
            btn.setFixedHeight(20)
        self.vol_page_prev.clicked.connect(lambda: self._vol_panel_turn(-1))
        self.vol_page_next.clicked.connect(lambda: self._vol_panel_turn(1))

        self.vol_panel_toggle = QPushButton(tr("queue.vol_collapse"))
        self.vol_panel_toggle.setObjectName("queueVolPageBtn")
        self.vol_panel_toggle.setToolTip(tr("queue.vol_toggle"))
        self.vol_panel_toggle.setStyleSheet("padding: 0px 6px; font-size: 10px;")
        self.vol_panel_toggle.setFixedHeight(20)
        self.vol_panel_toggle.clicked.connect(self._vol_panel_toggle_collapse)

        title_row.addWidget(self.vol_page_prev)
        title_row.addWidget(self.vol_page_label)
        title_row.addWidget(self.vol_page_next)
        title_row.addWidget(self.vol_panel_toggle)
        vp_root.addLayout(title_row)

        # ---- 可折叠的明细容器 ----
        self.vol_panel_body = QWidget()
        body_layout = QVBoxLayout(self.vol_panel_body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        # 网格：每行 [卷标签 | 小进度条 | 百分比]，2 组/行
        self.vol_panel_grid = QGridLayout()
        self.vol_panel_grid.setContentsMargins(0, 0, 0, 0)
        self.vol_panel_grid.setHorizontalSpacing(12)
        self.vol_panel_grid.setVerticalSpacing(4)
        body_layout.addLayout(self.vol_panel_grid)
        vp_root.addWidget(self.vol_panel_body)
        parent_layout.addWidget(self.vol_panel)

        # 面板单元格复用池：避免每次刷新都 deleteLater+重建控件（原本 12 卷 ×
        # 3 控件 = 36 个控件带动画，高频刷新时开销极大）。
        self._vol_panel_cells: list = []
        self._vol_panel_sig: tuple | None = None

    def _vol_panel_turn(self, delta: int) -> None:
        """翻页：只重算面板，不重建任务卡片。"""
        if self._vol_panel_page_count <= 1:
            return
        new_page = max(0, min(self._vol_panel_page + delta,
                              self._vol_panel_page_count - 1))
        if new_page == self._vol_panel_page:
            return
        self._vol_panel_page = new_page
        self._vol_panel_sig = None  # 强制刷新面板控件
        # 面板只显示书名 + 卷进度，用轻量快照即可，不必深拷贝整份队列
        self._refresh_volume_panel(self.store.queue_volume_snapshot())

    def _vol_panel_toggle_collapse(self) -> None:
        """折叠/展开分卷明细；标题行与翻页控件始终保留。"""
        self._vol_panel_collapsed = not self._vol_panel_collapsed
        self.vol_panel_body.setVisible(not self._vol_panel_collapsed)
        self.vol_panel_toggle.setText(
            tr("queue.vol_expand") if self._vol_panel_collapsed
            else tr("queue.vol_collapse"))

    def _refresh_volume_panel(self, tasks: list) -> None:
        """用当前所有分卷任务的逐卷明细填充常驻面板（纯读取展示）。"""
        try:
            vol_tasks = []
            for t in tasks or []:
                try:
                    vps = list((t.get("extra") or {}).get("volumes_progress") or [])
                except Exception:  # noqa: BLE001
                    vps = []
                if vps:
                    vol_tasks.append((t, vps))
            if not vol_tasks:
                self.vol_panel.setVisible(False)
                return
            self.vol_panel.setVisible(True)

            # 展平所有任务的卷：不再截断，全部卷都可通过翻页查看
            cells = []
            for t, vps in vol_tasks:
                bk = str((t.get("book", {}) or {}).get("title", "") or "")
                for i, v in enumerate(vps):
                    nm = str(v.get("name") or f"第{i + 1}卷")
                    if bk and len(vol_tasks) > 1:
                        nm = f"{bk[:6]}·{nm}"
                    st = str(v.get("status") or "waiting")
                    pc = 100 if st == "done" else int(v.get("progress", 0) or 0)
                    cells.append((nm, st, pc))

            # 分页：一屏固定 12 卷，超过则可翻页；页码越界时自动钳到末页
            total = len(cells)
            page_size = self.VOL_PANEL_PAGE_SIZE
            page_count = max(1, (total + page_size - 1) // page_size)
            self._vol_panel_total = total
            self._vol_panel_page_count = page_count
            if self._vol_panel_page >= page_count:
                self._vol_panel_page = page_count - 1
            elif self._vol_panel_page < 0:
                self._vol_panel_page = 0
            start = self._vol_panel_page * page_size
            page_cells = cells[start:start + page_size]
            self.vol_page_label.setText(f"{self._vol_panel_page + 1}/{page_count}")
            self.vol_page_prev.setEnabled(self._vol_panel_page > 0)
            self.vol_page_next.setEnabled(self._vol_panel_page < page_count - 1)
            # 单页装得下时隐藏翻页控件，界面更干净
            has_pages = page_count > 1
            for w in (self.vol_page_prev, self.vol_page_label, self.vol_page_next):
                w.setVisible(has_pages)

            book = vol_tasks[0][0].get("book", {}) or {}
            title = str(book.get("title", "") or "分卷任务")
            suffix = f"（+{len(vol_tasks) - 1} 个任务）" if len(vol_tasks) > 1 else ""
            self.vol_panel_title.setText(
                f"📂 分卷进度总览 · {title}{suffix} · 共 {total} 卷")
            accent, dark = self._bar_colors()  # QueueView 自身即 view，无 .view 属性

            # 数据签名：仅当展示内容（含标题/页码/折叠）变化时才更新控件，
            # 纯进度数值抖动若未改变任何整数百分比/状态则直接跳过，杜绝无谓重建。
            sig = (self.vol_panel_title.text(), tuple(page_cells), accent, dark,
                   self._vol_panel_page, self._vol_panel_collapsed)
            if sig == self._vol_panel_sig:
                return
            self._vol_panel_sig = sig

            # 复用单元格：不足则新建，多余则隐藏（不 deleteLater，避免动画对象
            # 反复创建销毁触发 Qt 底层 refcount 问题）。
            while len(self._vol_panel_cells) < len(page_cells):
                idx = len(self._vol_panel_cells)
                row, col = divmod(idx, 2)
                name_lbl = QLabel()
                name_lbl.setObjectName("queueVolPanelName")
                bar = GlowProgressBar(height=5)
                bar.apply_colors(accent, dark)
                pct_lbl = QLabel()
                pct_lbl.setObjectName("queueVolPanelPct")
                self.vol_panel_grid.addWidget(name_lbl, row, col * 3)
                self.vol_panel_grid.addWidget(bar, row, col * 3 + 1)
                self.vol_panel_grid.addWidget(pct_lbl, row, col * 3 + 2)
                self._vol_panel_cells.append(
                    {"name": name_lbl, "bar": bar, "pct": pct_lbl,
                     "_st": None, "_colors": None})
            for idx, cell in enumerate(self._vol_panel_cells):
                visible = idx < len(page_cells)
                cell["name"].setVisible(visible)
                cell["bar"].setVisible(visible)
                cell["pct"].setVisible(visible)
                if not visible:
                    continue
                nm, st, pc = page_cells[idx]
                if cell["name"].text() != nm:
                    cell["name"].setText(nm)
                    cell["name"].setToolTip(nm)
                if cell["_colors"] != (accent, dark):
                    cell["_colors"] = (accent, dark)
                    cell["bar"].apply_colors(accent, dark)
                cell["bar"].setValue(pc)
                cell["bar"].setFlowing(False)
                txt = "完成" if st == "done" else (f"{pc}%" if st != "waiting" else "—")
                if cell["pct"].text() != txt:
                    cell["pct"].setText(txt)
                if cell["_st"] != st:
                    cell["_st"] = st
                    cell["pct"].setProperty("volState", st)
                    _repolish(cell["pct"])
        except Exception:  # noqa: BLE001 - 面板展示异常绝不影响下载主流程
            self.vol_panel.setVisible(False)

    # ------------------------------------------------------------------ 调度

    def _schedule(self) -> None:
        """按并发数自动启动等待中的任务。

        定时器每 300ms 触发一次。此前每次都调用 queue_all()，而它会把
        整份队列（含每本书的 book / options / extra）深拷贝一遍：队列里
        几十上百个任务时，每秒就是十几次无谓的大对象复制，主线程会周期性
        卡顿。调度只需要 id + status，改用轻量快照；真要启动时才按 id
        取那一个任务的完整副本。
        """
        states = self.store.queue_statuses()
        running = sum(1 for t in states if t.get("status") == "downloading")
        capacity = self.concurrent_spin.value() - running
        if capacity <= 0:
            return
        for state in states:
            if capacity <= 0:
                break
            if state.get("status") != "waiting":
                continue
            task = self.store.queue_find(state.get("id", ""))
            # 取完整副本期间状态若已变化（例如被用户取消），跳过
            if task is None or task.get("status") != "waiting":
                continue
            self._start_task(task)
            capacity -= 1

    @staticmethod
    def _is_bili_task(task: Dict[str, Any]) -> bool:
        book = (task or {}).get("book", {}) or {}
        return str(book.get("source", "") or "").lower() in _BILI_SOURCES

    def _controller_for(self, task_id: str, task: Dict[str, Any]):
        """取（或按需创建）任务的哔哩提速控制器，仅存内存不写盘。

        下载默认即最优：长程实测 v6.0.19「探测 + 安全天花板」策略最快最稳
        （200 章 440s / 2 次 429），故不再提供档位切换，固定用该策略。
        """
        ctrl = self._speed_controllers.get(task_id)
        if ctrl is None:
            from ..bili_core import speedup as S
            ctrl = S.BiliSpeedController()
            ctrl.set_mode(S.MODE_RAGE)
            self._speed_controllers[task_id] = ctrl
        return ctrl

    def _start_task(self, task: Dict[str, Any]) -> None:
        book = task.get("book", {}) or {}
        downloader = self.get_downloader(book)
        if downloader is None:
            self.store.queue_update(task["id"], {
                "status": "failed", "message": "没有可用的下载内核插件",
            })
            self.refresh()
            return

        self.store.queue_update(task["id"], {
            "status": "downloading", "progress": 0,
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "start_ts": time.time(),
        })
        # 注意：状态切到 downloading 后，本函数末尾的 refresh() 会统一刷新
        # 卡片；进度回调只做局部更新，不能再依赖它来同步状态。
        # 只有哔哩任务才创建/透传提速控制器；其他内核不收到这个参数
        ctrl = self._controller_for(task["id"], task) if self._is_bili_task(task) else None
        worker = DownloadWorker(
            downloader, task.get("book", {}), task.get("save_path", ""),
            task.get("format", "txt"), self,
            options=task.get("options", {}),
            speedup_controller=ctrl,
        )
        worker.progress.connect(lambda p: self._on_progress(task["id"], p))
        # 分卷导出逐卷进度：明细写进任务 extra.volumes，卡片展开后逐卷显示。
        # 非分卷内核永不发此信号，行为与原来完全一致。
        worker.volume_progress.connect(
            lambda vols: self._on_volume_progress(task["id"], vols))
        worker.finished.connect(lambda r: self._on_finished(task["id"], r))
        worker.failed.connect(lambda msg: self._on_failed(task["id"], msg))
        worker.cancelled.connect(lambda: self._on_cancelled(task["id"]))
        self._runners[task["id"]] = worker
        worker.start()
        self.refresh()

    def _cleanup_runner(self, task_id: str) -> None:
        self._runners.pop(task_id, None)

    def _on_progress(self, task_id: str, progress: int) -> None:
        # 高频进度只改内存不写盘（分卷导出可达上千次回调）；任务终态由
        # _on_finished / _on_failed / _on_cancelled 统一落盘。
        self.store.queue_update(task_id, {"progress": progress}, save=False)
        # 只更新这一张卡片的进度条 / 百分比，不再 refresh() 整页。
        # 原实现每次回调都重建所有卡片和底部面板，分卷导出每秒数十次回调时
        # 主线程会被持续占用，是队列卡顿的主因。状态/计数由终态统一同步。
        card = self._cards.get(task_id)
        if card is not None:
            card.update_progress(progress)

    def _on_volume_progress(self, task_id: str, vols) -> None:
        """分卷导出：把每卷实时明细存进任务 extra，只刷新相关展示区。"""
        task = self.store.queue_find(task_id) or {}
        extra = dict(task.get("extra") or {})
        extra["volumes_progress"] = list(vols or [])
        # 同样不写盘：卷进度刷新极高，落盘交给任务终态。
        self.store.queue_update(task_id, {"extra": extra}, save=False)
        # 卡片局部更新 + 底部面板轻量快照；不再整页 refresh。
        card = self._cards.get(task_id)
        if card is not None:
            card.update_volumes(
                extra["volumes_progress"], str(task.get("status", "downloading")))
        self._refresh_volume_panel(self.store.queue_volume_snapshot())

    def _on_finished(self, task_id: str, result: DownloadResult) -> None:
        task = self.store.queue_find(task_id) or {}
        elapsed = time.time() - task.get("start_ts", time.time())
        updates = {
            "status": "done" if result.success else "failed",
            "progress": 100 if result.success else task.get("progress", 0),
            "message": result.message,
            "file_path": result.file_path or "",
            "elapsed": round(elapsed, 1),
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        # 分卷导出：把每卷最终明细（含成功/失败状态）写进任务，供卡片逐卷展示。
        result_extra = result.extra or {}
        if "volumes_progress" in result_extra:
            extra = dict(task.get("extra") or {})
            extra["volumes_progress"] = list(result_extra.get("volumes_progress") or [])
            extra["volumes"] = list(result_extra.get("volumes") or [])
            updates["extra"] = extra
        # 作者显示回填：队列卡片读 task.book.author，入队时可能为空；
        # EPUB 内作者来自详情，下载后由 result.extra.author 回填给任务。
        author = str((result.extra or {}).get("author") or "") if result.success else ""
        if author:
            book = dict(task.get("book") or {})
            if not str(book.get("author") or "").strip():
                book["author"] = author
                updates["book"] = book
        self.store.queue_update(task_id, updates)
        self._cleanup_runner(task_id)
        self.refresh()
        self.task_finished.emit(self.store.queue_find(task_id) or task)

    def _on_failed(self, task_id: str, message: str) -> None:
        task = self.store.queue_find(task_id) or {}
        elapsed = time.time() - task.get("start_ts", time.time())
        self.store.queue_update(task_id, {
            "status": "failed", "message": message, "elapsed": round(elapsed, 1),
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        self._cleanup_runner(task_id)
        self.refresh()
        self.task_finished.emit(self.store.queue_find(task_id) or task)

    def _on_cancelled(self, task_id: str) -> None:
        self.store.queue_update(task_id, {
            "status": "cancelled", "message": "用户取消",
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        self._cleanup_runner(task_id)
        self.refresh()

    # ------------------------------------------------------------------ 操作

    def add_task(self, book_info: Dict[str, Any], save_path: str, fmt: str = "txt",
                 options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """入队一个下载任务。options 可含 start_chapter/end_chapter/filename_template。"""
        task = self.store.queue_add({
            "book": dict(book_info),
            "save_path": save_path,
            "format": fmt,
            "options": dict(options or {}),
        })
        self.refresh()
        return task

    def _current_task(self) -> Optional[Dict[str, Any]]:
        if not self._selected_id:
            return None
        return self.store.queue_find(self._selected_id)

    def _on_card_clicked(self, task_id: str) -> None:
        self._selected_id = task_id
        for tid, card in self._cards.items():
            card.set_selected(tid == task_id)

    def pause_selected(self) -> None:
        task = self._current_task()
        if not task or task.get("status") != "downloading":
            QMessageBox.information(self, tr("common.tip"), tr("queue.select_downloading"))
            return
        runner = self._runners.get(task["id"])
        if runner:
            runner.pause()
        self.store.queue_update(task["id"], {"status": "paused"})
        self.refresh()

    def resume_selected(self) -> None:
        task = self._current_task()
        if not task or task.get("status") != "paused":
            QMessageBox.information(self, tr("common.tip"), tr("queue.select_paused"))
            return
        runner = self._runners.get(task["id"])
        if runner:
            runner.resume()
            self.store.queue_update(task["id"], {"status": "downloading"})
        else:
            # 线程已不存在，重新排队
            self.store.queue_update(task["id"], {"status": "waiting"})
        self.refresh()

    def cancel_selected(self) -> None:
        task = self._current_task()
        if not task or task.get("status") not in ("downloading", "paused", "waiting"):
            QMessageBox.information(self, tr("common.tip"), tr("queue.select_cancelable"))
            return
        runner = self._runners.get(task["id"])
        if runner:
            runner.cancel()
        else:
            self.store.queue_update(task["id"], {"status": "cancelled"})
        self.refresh()

    def retry_selected(self) -> None:
        task = self._current_task()
        if not task or task.get("status") not in ("failed", "cancelled", "interrupted"):
            QMessageBox.information(self, tr("common.tip"), tr("queue.select_failed"))
            return
        self.store.queue_update(task["id"], {
            "status": "waiting", "progress": 0, "message": "",
        })
        self.refresh()

    def clear_finished(self) -> None:
        n = self.store.queue_clear_finished()
        self.refresh()
        self.count_label.setText(tr("queue.count_cleared", n=n))

    def remove_selected(self, task_id: Optional[str] = None) -> None:
        """移除指定（或当前选中）的任意状态任务，含正在下载的任务。

        正在下载的任务会先协作取消线程，避免回调在任务删除后又写回状态；
        取消是异步的，这里不等线程结束，回调里 queue_update 找不到任务会静默失败。
        """
        tid = task_id or self._selected_id
        task = self.store.queue_find(tid) if tid else None
        if not task:
            QMessageBox.information(self, tr("common.tip"), tr("queue.select_remove"))
            return
        runner = self._runners.get(tid)
        if runner is not None:
            runner.cancel()
        self.store.queue_remove(tid)
        self._cleanup_runner(tid)
        if self._selected_id == tid:
            self._selected_id = ""
        self.refresh()
        self.count_label.setText(tr("queue.count_removed", n=1))

    def clear_unfinished(self) -> None:
        """批量清除所有未完成任务（等待/下载中/暂停/中断）。"""
        # 先取消所有活跃下载线程，避免删除后回调把状态写回已不存在的任务
        for tid, runner in list(self._runners.items()):
            runner.cancel()
            self._cleanup_runner(tid)
        n = self.store.queue_clear_unfinished()
        if self._selected_id:
            self._selected_id = ""
        self.refresh()
        self.count_label.setText(tr("queue.count_cleared", n=n))

    def _go_search(self) -> None:
        """空状态「去搜索」：切到搜索页。"""
        goto_search_page(self)

    def _show_context_menu_for(self, task_id: str, pos) -> None:
        menu = QMenu(self)
        task = self.store.queue_find(task_id) if task_id else None
        if task:
            status = task.get("status")
            if status == "downloading":
                a = menu.addAction(tr("queue.pause"))
                a.triggered.connect(self.pause_selected)
                a = menu.addAction(tr("queue.cancel"))
                a.triggered.connect(self.cancel_selected)
            elif status == "paused":
                a = menu.addAction(tr("queue.resume"))
                a.triggered.connect(self.resume_selected)
                a = menu.addAction(tr("queue.cancel"))
                a.triggered.connect(self.cancel_selected)
            elif status in ("failed", "cancelled", "interrupted"):
                a = menu.addAction(tr("queue.retry"))
                a.triggered.connect(self.retry_selected)
        # 无论任务当前状态，都可直接移除该任务 / 批量清除未完成
        a = menu.addAction(tr("queue.remove"))
        a.triggered.connect(lambda checked=False, tid=task_id: self.remove_selected(tid))
        a = menu.addAction(tr("queue.clear_unfinished"))
        a.triggered.connect(self.clear_unfinished)
        a = menu.addAction(tr("queue.clear_done"))
        a.triggered.connect(self.clear_finished)
        menu.exec(pos)

    def _show_context_menu(self, pos) -> None:
        """兼容旧调用：以当前选中卡片为准。"""
        self._show_context_menu_for(self._selected_id, pos)

    # ------------------------------------------------------------------ 刷新

    def refresh(self) -> None:
        tasks = self.store.queue_all()
        self.stack.setCurrentIndex(0 if tasks else 1)

        # 分批渲染：活跃任务（下载中/等待/暂停）必须可见，排在前面；
        # 已完成/失败的按原顺序排在后面。只给前 _visible_limit 条建卡片。
        active_states = ("downloading", "waiting", "paused")
        ordered = ([t for t in tasks if t.get("status") in active_states]
                   + [t for t in tasks if t.get("status") not in active_states])
        visible = ordered[:self._visible_limit]
        ids = {t.get("id") for t in visible}
        # 移除已不存在或已翻出可见范围的卡片
        for tid, card in list(self._cards.items()):
            if tid not in ids:
                self.card_layout.removeWidget(card)
                card.deleteLater()
                self._cards.pop(tid, None)
        if self._selected_id not in ids:
            self._selected_id = ""
        # 任务已移除且无运行线程时才回收提速控制器，避免误伤进行中的下载
        for tid in list(self._speed_controllers):
            if tid not in ids and tid not in self._runners:
                self._speed_controllers.pop(tid, None)

        # 复用 / 新建卡片，只更新内容。卡片自身有数据签名缓存，数据没变
        # 会整段跳过，避免重复 setPixmap/setStyleSheet 触发 none_dealloc。
        for t in visible:
            tid = t.get("id", "")
            card = self._cards.get(tid)
            if card is None:
                card = TaskCard(self, self.card_list)
                card.clicked.connect(self._on_card_clicked)
                self._cards[tid] = card
                self.card_layout.insertWidget(self.card_layout.count() - 1, card)
            card.update_data(t, tid == self._selected_id)

        remain = len(ordered) - len(visible)
        self.btn_more.setVisible(remain > 0)
        if remain > 0:
            self.btn_more.setText(tr("queue.load_more", n=remain))

        # 方案B：底部常驻分卷进度面板（纯展示，异常已内部兜底）
        self._refresh_volume_panel(tasks)

        active = sum(
            1 for t in tasks if t.get("status") in active_states
        )
        self.count_label.setText(tr(
            "queue.count", n=len(tasks), active=active,
            limit=self.concurrent_spin.value(),
        ))

    def retranslate(self) -> None:
        """语言切换后刷新文案。"""
        self.concurrent_label.setText(tr("queue.concurrent"))
        self.btn_pause.setText(tr("queue.pause"))
        self.btn_resume.setText(tr("queue.resume"))
        self.btn_cancel.setText(tr("queue.cancel"))
        self.btn_retry.setText(tr("queue.retry"))
        self.btn_clear.setText(tr("queue.clear_done"))
        self.btn_remove.setText(tr("queue.remove"))
        self.btn_clear_unfinished.setText(tr("queue.clear_unfinished"))
        self.btn_go_search.setText(tr("queue.go_search"))
        self.btn_more.setText(tr("queue.load_more", n=0))
        self.empty_title.setText(tr("queue.empty_title"))
        self.empty_hint.setText(tr("queue.empty_hint"))
        # 分卷明细面板：翻页/折叠按钮此前是中文硬编码，且不在重译范围内
        if hasattr(self, "vol_page_prev"):
            self.vol_page_prev.setText(tr("queue.vol_prev_short"))
            self.vol_page_prev.setToolTip(tr("queue.vol_prev"))
        if hasattr(self, "vol_page_next"):
            self.vol_page_next.setText(tr("queue.vol_next_short"))
            self.vol_page_next.setToolTip(tr("queue.vol_next"))
        if hasattr(self, "vol_panel_toggle"):
            self.vol_panel_toggle.setToolTip(tr("queue.vol_toggle"))
            self.vol_panel_toggle.setText(
                tr("queue.vol_expand") if getattr(self, "_vol_panel_collapsed", False)
                else tr("queue.vol_collapse"))
        # 卡片内的状态 / 耗时文案由 update_data 重新 tr() 生成
        self.refresh()
