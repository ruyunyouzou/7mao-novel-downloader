"""历史记录标签页：查看下载历史、筛选、重试、清空、导出 CSV。

界面（B2 任务卡片流）：
- 每条记录一张卡片，卡片左侧是「书名首字」封面位（不加国徽），
  其余每一项信息（作者 / 格式 / 结果 / 章节 / 耗时 / 时间）前都带一个国徽。
- 信息行整体右对齐，书名与元信息之间有一条细分隔线。
"""

from __future__ import annotations

import csv
import re
from typing import Any, Dict, List

from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QScrollArea, QFrame, QLabel,
    QLineEdit, QPushButton, QComboBox, QMenu, QMessageBox, QStackedWidget,
)

from ..datastore import DataStore
from .. import filedialogs as _fd
from ..i18n import tr
from ..style import ACCENT, TEXT_DIM
from ..widgets import apply_nation_icon, nation_icon, goto_search_page
from ._card_base import _CardBase


COLUMNS = [
    "hist.col.time", "hist.col.title", "hist.col.author",
    "hist.col.format", "hist.col.result", "hist.col.elapsed",
    "hist.col.note",
]


def _note_text(rec: Dict[str, Any]) -> str:
    """历史卡片的章节/备注：优先章节数，其次消息，最后兜底。"""
    msg = str(rec.get("message", "") or "")
    note = str(rec.get("note", "") or "")
    m = re.search(r"(\d+\s*/\s*\d+\s*章|\d+\s*章)", msg + " " + note)
    if m:
        return m.group(1)
    if msg:
        return msg[:18]
    if note:
        return note[:18]
    return "—"


class HistoryCard(_CardBase):
    """B2 历史卡片。封面位不用国徽，其余每项信息前带一个国徽。"""

    CARD_OBJECT = "histTaskCard"
    COVER_OBJECT = "histCover"
    TITLE_OBJECT = "histCardTitle"
    LINE_OBJECT = "histCardLine"
    META_OBJECT = "histMetaText"
    PILL_OBJECT = "histStatusPill"
    STATUS_OBJECT = "histStatusText"

    def __init__(self, view, parent=None) -> None:
        super().__init__(view, "", parent)

    def _build_fields(self) -> None:
        # 标签行：作者 + 格式
        self.author = self._chip(self.tags)
        self._add_tag(self.author)
        self.fmt = self._chip(self.tags)
        self._add_tag(self.fmt)
        self._finish_tags()

        # 右对齐元信息行：章节 / 耗时 / 时间
        self.chapter = self._chip(self.meta)
        self.elapsed = self._chip(self.meta)
        self.time = self._chip(self.meta)

    def update_data(self, rec: Dict[str, Any], selected: bool = False) -> None:
        # 签名缓存：数据没变就整段跳过。
        # 实测同一批卡片重复 update 5 次就会触发 PySide6 none_dealloc 致命错误
        # （根因是 _apply_status 反复 setPixmap/setStyleSheet、set_selected 反复
        # polish）；而一次建 1000 张新卡片反而完全正常。搜索框每次筛选、加载
        # 更多、下载完成刷新都会遍历现有卡片重复 update，必须在这里挡住。
        sig = (
            rec.get("id"), rec.get("success"), rec.get("title"),
            rec.get("file_path"), rec.get("cover"), rec.get("author"),
            rec.get("format"), rec.get("message"), rec.get("note"),
            rec.get("elapsed"), rec.get("time"), selected,
        )
        if getattr(self, "_data_sig", None) == sig:
            return
        self._data_sig = sig  # type: ignore[attr-defined]
        self.item_id = rec.get("id", "")
        ok = bool(rec.get("success"))
        title = rec.get("title", "")
        self._set_title(title)
        self._set_cover(title, str(rec.get("file_path", "") or ""),
                        str(rec.get("cover", "") or ""))

        self.author.set_icon(self.nations["author"])
        self.author.set_text(str(rec.get("author", "") or "—"))

        self.fmt.set_icon(self.nations["fmt"])
        self.fmt.set_text(str(rec.get("format", "") or "—").upper())

        result_text = tr("hist.success") if ok else tr("hist.failed")
        dot_color, text_color = ("#66bb6a", "#2e7d32") if ok else ("#ef5350", "#c62828")
        self._apply_status(result_text, dot_color, text_color, self.nations["status"])

        self.chapter.set_icon(self.nations["chapter"])
        note = _note_text(rec)
        self.chapter.set_text(note, str(rec.get("message", "") or note))

        self.elapsed.set_icon(self.nations["elapsed"])
        # hist.col.elapsed 三语均已带单位（耗时(s)/Elapsed(s)/Время(с)），不再重复拼 s
        self.elapsed.set_text(f"{tr('hist.col.elapsed')} {rec.get('elapsed', '')}")

        self.time.set_icon(self.nations["time"])
        self.time.set_text(str(rec.get("time", ""))[:16])

        self.set_selected(selected)


class HistoryView(QWidget):
    """历史记录视图。"""

    # 一屏最多建多少张卡片。每张卡片约 15 个 QWidget，3000 条历史就是
    # 4.5 万个控件：实测 refresh 要 4.5 秒（主线程冻结 → Windows「未响应」），
    # 还会触发 PySide6 none_dealloc 致命错误。分批渲染，首次只建一页。
    PAGE_SIZE = 100

    request_retry = Signal(dict)  # 请求重试某本书

    def __init__(self, store: DataStore, parent=None) -> None:
        super().__init__(parent)
        self.store = store
        self._records: List[Dict[str, Any]] = []
        self._cards: Dict[str, HistoryCard] = {}
        self._selected_id = ""
        self._visible_limit = self.PAGE_SIZE  # 当前渲染到第几条（分批加载）
        # 搜索防抖：历史页虽复用了卡片，但每敲一字仍要遍历全部记录 + 更新
        # 所有卡片。大量历史时连续输入会卡主线程，统一延迟 200ms 合并。
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(200)
        self._filter_timer.timeout.connect(self._apply_filter)
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(tr("hist.filter"))
        self.search_edit.textChanged.connect(self._on_search_changed)
        bar.addWidget(self.search_edit)

        self.result_combo = QComboBox()
        self.result_combo.addItems([
            tr("hist.all_results"), tr("hist.success"), tr("hist.failed"),
        ])
        # 用索引判断筛选，避免受翻译后的文字影响
        self.result_combo.currentIndexChanged.connect(self._on_result_filter_changed)
        bar.addWidget(self.result_combo)

        bar.addStretch()

        # (属性名, 文案 key, 国徽, 是否危险, 回调)
        btn_specs = [
            ("btn_retry", "hist.retry_failed", "liyue", False, self.retry_selected_failed),
            ("btn_export", "hist.export_csv", "fontaine", False, self.export_csv),
            ("btn_remove", "hist.remove_selected", "sumeru", True, self.remove_selected),
            ("btn_clear", "hist.clear", "inazuma", True, self.clear_all),
        ]
        for attr, key, nation, danger, cb in btn_specs:
            b = QPushButton(tr(key))
            b.setObjectName("histDanger" if danger else "histAction")
            b.setProperty("danger", "true" if danger else "false")
            apply_nation_icon(b, nation, ACCENT, 15)
            b.clicked.connect(cb)
            setattr(self, attr, b)
            bar.addWidget(b)

        layout.addLayout(bar)

        # ---- 卡片流 / 空状态 堆叠 ----
        self.card_area = QScrollArea()
        self.card_area.setObjectName("histCardArea")
        self.card_area.setWidgetResizable(True)
        self.card_area.setFrameShape(QFrame.NoFrame)
        self.card_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.card_list = QWidget()
        self.card_list.setObjectName("histCardList")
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
        self.empty_title = QLabel(tr("hist.empty_title"))
        self.empty_title.setAlignment(Qt.AlignCenter)
        self.empty_title.setStyleSheet("font-size:16px; font-weight:bold;")
        ev.addWidget(self.empty_title)
        self.empty_hint = QLabel(tr("hist.empty_hint"))
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setStyleSheet(f"color: {TEXT_DIM}; font-size:12px;")
        ev.addWidget(self.empty_hint)
        self.btn_go_search = QPushButton(tr("hist.go_search"))
        self.btn_go_search.setObjectName("histGoSearch")
        self.btn_go_search.setStyleSheet(
            f"QPushButton#histGoSearch {{ color: {ACCENT}; border: 1px solid {ACCENT}; "
            f"border-radius: 14px; padding: 5px 18px; background: transparent; }}")
        self.btn_go_search.clicked.connect(self._go_search)
        ev.addWidget(self.btn_go_search, 0, Qt.AlignCenter)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.card_area)
        self.stack.addWidget(self.empty_widget)
        layout.addWidget(self.stack, 1)

        # 底部统计胶囊
        stat_bar = QHBoxLayout()
        stat_bar.setSpacing(6)
        self.stat_total = QLabel()
        self.stat_success = QLabel()
        self.stat_failed = QLabel()
        for lab in (self.stat_total, self.stat_success, self.stat_failed):
            lab.setObjectName("histStatPill")
            stat_bar.addWidget(lab)
        stat_bar.addStretch()
        self.count_label = QLabel()
        self.count_label.setStyleSheet(f"color: {TEXT_DIM};")
        stat_bar.addWidget(self.count_label)
        # 分批加载：数据很多时只渲染前 N 张卡片，点这里再追加一页。
        self.btn_more = QPushButton(tr("hist.load_more", n=0))
        self.btn_more.setObjectName("histAction")
        self.btn_more.clicked.connect(self._load_more)
        self.btn_more.setVisible(False)
        stat_bar.addWidget(self.btn_more)
        layout.addLayout(stat_bar)

    def refresh(self) -> None:
        self._records = self.store.history_all()
        self._visible_limit = self.PAGE_SIZE  # 数据变化后回到第一页
        self._apply_filter()

    def _on_search_changed(self, _text: str = "") -> None:
        """搜索输入防抖：200ms 内连续按键只筛一次。"""
        self._filter_timer.start(200)

    def _on_result_filter_changed(self, _index: int = 0) -> None:
        """筛选条件变化：回到第一页再筛。"""
        self._visible_limit = self.PAGE_SIZE
        self._apply_filter()

    def _load_more(self) -> None:
        """追加下一页卡片（不是全量重建，已有卡片复用）。"""
        self._visible_limit += self.PAGE_SIZE
        self._apply_filter()

    def _apply_filter(self) -> None:
        keyword = self.search_edit.text().strip().lower()
        result_idx = self.result_combo.currentIndex()  # 0=全部 1=成功 2=失败
        rows = []
        for r in self._records:
            if result_idx == 1 and not r.get("success"):
                continue
            if result_idx == 2 and r.get("success"):
                continue
            if keyword and keyword not in (
                f"{r.get('title','')} {r.get('author','')} {r.get('book_id','')}".lower()
            ):
                continue
            rows.append(r)

        # 空状态：仅在「总记录数」为 0 时显示引导；筛选后无结果显示空卡片区
        self.stack.setCurrentIndex(0 if self._records else 1)

        # 分批渲染：只给前 _visible_limit 条建卡片。统计与筛选仍基于全部记录，
        # 只有「建控件」这一步被限制，避免几千张卡片一次压垮主线程。
        visible = rows[:self._visible_limit]
        ids = {r.get("id") for r in visible}
        for rid, card in list(self._cards.items()):
            if rid not in ids:
                self.card_layout.removeWidget(card)
                card.deleteLater()
                self._cards.pop(rid, None)
        if self._selected_id not in ids:
            self._selected_id = ""

        for rec in visible:
            rid = rec.get("id", "")
            card = self._cards.get(rid)
            if card is None:
                card = HistoryCard(self, self.card_list)
                card.clicked.connect(self._on_card_clicked)
                self._cards[rid] = card
                self.card_layout.insertWidget(self.card_layout.count() - 1, card)
            card.update_data(rec, rid == self._selected_id)

        remain = len(rows) - len(visible)
        self.btn_more.setVisible(remain > 0)
        if remain > 0:
            self.btn_more.setText(tr("hist.load_more", n=remain))

        # 统计胶囊：基于全部记录
        total = len(self._records)
        n_ok = sum(1 for r in self._records if r.get("success"))
        n_fail = total - n_ok
        self.stat_total.setText(tr("hist.stat_total", n=total))
        self.stat_success.setText(tr("hist.stat_success", n=n_ok))
        self.stat_failed.setText(tr("hist.stat_failed", n=n_fail))

        count_text = tr("hist.count", n=len(rows))
        if keyword or result_idx != 0:
            count_text += tr("hist.count_filtered", n=total)
        self.count_label.setText(count_text)

    def _on_card_clicked(self, record_id: str) -> None:
        self._selected_id = record_id
        for rid, card in self._cards.items():
            card.set_selected(rid == record_id)

    def retry_selected_failed(self) -> None:
        rec = next((r for r in self._records if r.get("id") == self._selected_id), None)
        if not rec:
            QMessageBox.information(self, tr("common.tip"), tr("hist.select_failed"))
            return
        if rec.get("success"):
            QMessageBox.information(self, tr("common.tip"), tr("hist.retry_not_needed"))
            return
        self.request_retry.emit({
            "id": rec.get("book_id", ""),
            "title": rec.get("title", ""),
            "author": rec.get("author", ""),
            "source": rec.get("source", ""),
        })

    def export_csv(self) -> None:
        path = _fd.save_file(
            self, "导出历史记录", "下载历史.csv", "CSV 文件 (*.csv)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([tr(k) for k in COLUMNS])
                for r in self._records:
                    writer.writerow([
                        r.get("time", ""), r.get("title", ""), r.get("author", ""),
                        r.get("format", ""),
                        tr("hist.success") if r.get("success") else tr("hist.failed"),
                        r.get("elapsed", ""), r.get("message", ""),
                    ])
            QMessageBox.information(self, tr("common.export_success"),
                                    tr("hist.exported_to", path=path))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "导出失败", str(exc))

    def remove_selected(self) -> None:
        """删除当前选中的单条历史记录（此前 datastore 有 history_remove 却无入口）。"""
        if not self._selected_id:
            QMessageBox.information(self, tr("common.tip"), tr("hist.select_record"))
            return
        rec = next((r for r in self._records if r.get("id") == self._selected_id), None)
        name = str((rec or {}).get("title", "") or "")
        if QMessageBox.question(
            self, tr("common.confirm"),
            tr("hist.confirm_remove_body", title=name),
            QMessageBox.Yes | QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        if self.store.history_remove(self._selected_id):
            self._selected_id = ""
            self.refresh()

    def clear_all(self) -> None:
        if QMessageBox.question(
            self, tr("common.confirm"), tr("hist.confirm_clear_body"),
            QMessageBox.Yes | QMessageBox.No,
        ) == QMessageBox.Yes:
            self.store.history_clear()
            self.refresh()

    def _go_search(self) -> None:
        """空状态「去搜索」：切到搜索页。"""
        goto_search_page(self)

    def _show_context_menu_for(self, record_id: str, pos) -> None:
        menu = QMenu(self)
        self._selected_id = record_id
        a = menu.addAction(tr("hist.retry_failed"))
        a.triggered.connect(self.retry_selected_failed)
        a = menu.addAction(tr("hist.export_csv"))
        a.triggered.connect(self.export_csv)
        menu.addSeparator()
        a = menu.addAction(tr("hist.remove_selected"))
        a.triggered.connect(self.remove_selected)
        menu.exec(pos)

    def _show_context_menu(self, pos) -> None:
        """兼容旧调用：以当前选中卡片为准。"""
        self._show_context_menu_for(self._selected_id, pos)

    def add_record(self, book_info: Dict[str, Any], fmt: str, success: bool,
                   message: str = "", elapsed: float = 0.0, file_path: str = "") -> None:
        """供主程序在下载完成时调用，写入历史。"""
        self.store.history_add({
            "book_id": book_info.get("id", ""),
            "title": book_info.get("title", ""),
            "author": book_info.get("author", ""),
            "format": fmt,
            "success": success,
            "message": message,
            "elapsed": elapsed,
            "file_path": file_path,
            # 封面 URL 随记录落库：本地文件被删时仍能显示封面
            "cover": book_info.get("cover", ""),
            # 书源随记录落库：失败重试要靠它选对内核
            "source": book_info.get("source", ""),
        })
        self.refresh()

    def retranslate(self) -> None:
        """语言切换后刷新文案。"""
        self.search_edit.setPlaceholderText(tr("hist.filter"))
        result_idx = self.result_combo.currentIndex()
        self.result_combo.blockSignals(True)
        self.result_combo.clear()
        self.result_combo.addItems([
            tr("hist.all_results"), tr("hist.success"), tr("hist.failed"),
        ])
        self.result_combo.setCurrentIndex(max(0, result_idx))
        self.result_combo.blockSignals(False)
        self.btn_retry.setText(tr("hist.retry_failed"))
        self.btn_export.setText(tr("hist.export_csv"))
        self.btn_clear.setText(tr("hist.clear"))
        self.btn_go_search.setText(tr("hist.go_search"))
        self.empty_title.setText(tr("hist.empty_title"))
        self.empty_hint.setText(tr("hist.empty_hint"))
        # 卡片内的结果 / 耗时文案由 update_data 重新 tr() 生成
        self._apply_filter()
