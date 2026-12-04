# -*- coding: utf-8 -*-
"""GUI规则导航页：把外部导入的乱 EPUB 用本软件的 EPUB 规则重新生成。

页面职责（只做 EPUB，与 TXT 无关）：
1. 选一本/多本外部 EPUB 进列表（可来自书架里已导入的本地书，或磁盘任意位置）；
2. 在列表里选中一本，打开与文库8/哔哩/阅读书源完全相同的下载选项对话框，
   配置这本书要用的 EPUB 规则（字体、标题颜色、对话高亮、章题图、章尾图、
   智能选题、章节范围）；
3. 点「加入队列重建（当前书）」只把选中的这一本入队，后台由 GuiRuleDownloader
   用统一 build_txt 渲染器重建；列表里的其它书保持不动，可逐本单独处理。

页面本身不做任何解析/渲染——只负责收集路径和选项，避免阻塞 UI。

视觉：跟随全局深浅主题与主题色（与 Calibre / 帮助页同一套配色语言）——
渐变 Hero + 分区卡片 + 空状态引导 + 主次分级按钮。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from PySide6.QtCore import Qt, QSize
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QMessageBox, QPushButton, QStackedWidget, QVBoxLayout, QWidget,
)

from .. import filedialogs as _fd
from .. import nation_theme
from ..i18n import tr
from ..style import (
    BG, BG_CARD, BG_HOVER, BG_INPUT, BORDER, SUCCESS, TEXT, TEXT_DIM, TEXT_FAINT,
    accent_color, modern_scrollbar_qss,
)
from ..widgets import nation_icon


# ---------------------------------------------------------------- 配色工具
def _with_alpha(color: str, alpha: int) -> str:
    c = QColor(color)
    c.setAlpha(alpha)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha / 255:.2f})"


def _lighten(color: str, factor: int = 115) -> str:
    return QColor(color).lighter(factor).name()


def _palette(dark: bool, accent: str) -> dict:
    if dark:
        p = dict(page=BG, card=BG_CARD, input=BG_INPUT, line=BORDER,
                 text=TEXT, dim=TEXT_DIM, faint=TEXT_FAINT, hover=BG_HOVER,
                 accent=accent, ok=SUCCESS)
    else:
        p = dict(page="#f4f2f7", card="#ffffff", input="#ffffff",
                 line="#ddd8e3", text="#241f2c", dim="#746c80",
                 faint="#9a92a5", hover="#eeebf3", accent=accent,
                 ok="#2e7d32")
    # 尊重用户在设置里自定义的功能卡片色
    p["card"] = nation_theme.resolved_card_bg(p["card"])
    return p


class GuiRuleView(QWidget):
    """GUI规则独立页。"""

    def __init__(self, main_window, parent=None) -> None:
        super().__init__(parent)
        self.mw = main_window
        self.store = getattr(main_window, "store", None)
        if self.store is None:
            from ..datastore import DataStore
            self.store = DataStore()
        self._paths: List[str] = []
        # 每本书独立保存本次规则/封面；key 是 EPUB 路径。
        self._options_by_path: Dict[str, Dict[str, Any]] = {}
        self._palette_data: Optional[dict] = None
        self._build_ui()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        self.setObjectName("guiRulePage")
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        # ---------- Hero
        self.hero = QFrame()
        self.hero.setObjectName("guiRuleHero")
        hero_lay = QHBoxLayout(self.hero)
        hero_lay.setContentsMargins(20, 15, 20, 15)
        hero_lay.setSpacing(16)

        self.hero_icon = QLabel()
        self.hero_icon.setObjectName("guiRuleHeroIcon")
        self.hero_icon.setFixedSize(38, 38)
        hero_lay.addWidget(self.hero_icon)

        hero_text = QVBoxLayout()
        hero_text.setSpacing(4)
        self.hero_title = QLabel(tr("gui_rule.hero_title"))
        self.hero_title.setObjectName("guiRuleHeroTitle")
        self.hero_sub = QLabel(tr("gui_rule.hero_sub"))
        self.hero_sub.setObjectName("guiRuleHeroSub")
        self.hero_sub.setWordWrap(True)
        hero_text.addWidget(self.hero_title)
        hero_text.addWidget(self.hero_sub)
        hero_lay.addLayout(hero_text, 1)

        self.hero_badges: List[QLabel] = []
        badge_keys = ("gui_rule.badge_epub", "gui_rule.badge_art",
                      "gui_rule.badge_rules")
        badge_box = QVBoxLayout()
        badge_box.setSpacing(5)
        for key in badge_keys:
            badge = QLabel(tr(key))
            badge.setObjectName("guiRuleBadge")
            self.hero_badges.append(badge)
            badge_box.addWidget(badge)
        hero_lay.addLayout(badge_box)
        root.addWidget(self.hero)

        # ---------- 说明
        self.tip = QLabel(tr("gui_rule.how"))
        self.tip.setObjectName("guiRuleTip")
        self.tip.setWordWrap(True)
        root.addWidget(self.tip)

        # ---------- 步骤 1：选书
        self.section1 = QFrame()
        self.section1.setObjectName("guiRuleSection")
        s1 = QVBoxLayout(self.section1)
        s1.setContentsMargins(14, 12, 14, 12)
        s1.setSpacing(9)
        self.step1 = QLabel(tr("gui_rule.step1"))
        self.step1.setObjectName("guiRuleStep")
        s1.addWidget(self.step1)

        file_row = QHBoxLayout()
        file_row.setSpacing(12)
        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.file_list.setObjectName("guiRuleFileList")
        self.file_list.itemSelectionChanged.connect(self._update_status)
        self.empty_hint = QLabel(tr("gui_rule.empty_hint"))
        self.empty_hint.setObjectName("guiRuleEmpty")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.file_stack = QStackedWidget()
        self.file_stack.addWidget(self.file_list)
        self.file_stack.addWidget(self.empty_hint)
        file_row.addWidget(self.file_stack, 4)

        actions = QVBoxLayout()
        actions.setSpacing(8)
        self.btn_add = QPushButton(tr("gui_rule.add"))
        self.btn_add.setObjectName("guiRuleAddBtn")
        self.btn_add.clicked.connect(self.add_epubs)
        self.btn_remove = QPushButton(tr("gui_rule.remove"))
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_clear = QPushButton(tr("gui_rule.clear"))
        self.btn_clear.clicked.connect(self.clear_all)
        for btn in (self.btn_add, self.btn_remove, self.btn_clear):
            btn.setObjectName("guiRuleBtn")
            actions.addWidget(btn)
        actions.addStretch()
        file_row.addLayout(actions, 1)
        s1.addLayout(file_row, 1)
        root.addWidget(self.section1, 1)

        # ---------- 步骤 2：规则与重建
        self.section2 = QFrame()
        self.section2.setObjectName("guiRuleSection")
        s2 = QVBoxLayout(self.section2)
        s2.setContentsMargins(14, 12, 14, 12)
        s2.setSpacing(9)
        self.step2 = QLabel(tr("gui_rule.step2"))
        self.step2.setObjectName("guiRuleStep")
        s2.addWidget(self.step2)

        run_row = QHBoxLayout()
        run_row.setSpacing(10)
        self.status = QLabel("")
        self.status.setObjectName("guiRuleStatus")
        self.status.setWordWrap(True)
        run_row.addWidget(self.status, 1)
        self.btn_options = QPushButton(tr("gui_rule.options"))
        self.btn_options.setObjectName("guiRuleBtn")
        self.btn_options.clicked.connect(self.open_options)
        self.btn_start = QPushButton(tr("gui_rule.start"))
        self.btn_start.setObjectName("guiRuleStartBtn")
        self.btn_start.setProperty("accent", "true")
        self.btn_start.clicked.connect(self.start_rebuild)
        run_row.addWidget(self.btn_options)
        run_row.addWidget(self.btn_start)
        s2.addLayout(run_row)
        root.addWidget(self.section2)

        self.apply_colors()
        self._update_status()

    # ------------------------------------------------------------------ 单本配置
    def _selected_path(self) -> str:
        """规则设置与加入队列都只作用于当前选中的那一本书。"""
        items = self.file_list.selectedItems()
        if not items:
            return ""
        return str(items[0].data(Qt.UserRole) or "")

    def _display_name(self, path: str) -> str:
        name = os.path.basename(str(path or ""))
        if path in self._options_by_path:
            return f"{name}  ·  {tr('gui_rule.configured')}"
        return name

    def _update_item_label(self, path: str) -> None:
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            if str(item.data(Qt.UserRole) or "") != path:
                continue
            row = self.file_list.itemWidget(item)
            if row is None:
                continue
            name = row.findChild(QLabel, "grName")
            if name is not None:
                name.setText(self._display_name(path))
            break

    def _refresh_item_labels(self) -> None:
        for i in range(self.file_list.count()):
            item = self.file_list.item(i)
            path = str(item.data(Qt.UserRole) or "")
            row = self.file_list.itemWidget(item)
            if row is None:
                continue
            name = row.findChild(QLabel, "grName")
            if name is not None:
                name.setText(self._display_name(path))

    # ------------------------------------------------------------------ 文件操作
    def add_epubs(self) -> None:
        paths = list(_fd.open_files(
            self, tr("gui_rule.choose_title"), "",
            "EPUB 文件 (*.epub);;所有文件 (*.*)",
        ) or [])
        added = 0
        for path in paths:
            if not path or not os.path.isfile(path) or not str(path).lower().endswith(".epub"):
                continue
            if path in self._paths:
                continue
            self._paths.append(path)
            item = QListWidgetItem()
            item.setData(Qt.UserRole, path)
            item.setSizeHint(QSize(10, 46))
            row = QWidget()
            row_lay = QVBoxLayout(row)
            row_lay.setContentsMargins(6, 4, 6, 4)
            row_lay.setSpacing(1)
            name = QLabel(self._display_name(path))
            name.setObjectName("grName")
            detail = QLabel(path)
            detail.setObjectName("grPath")
            row_lay.addWidget(name)
            row_lay.addWidget(detail)
            self.file_list.addItem(item)
            self.file_list.setItemWidget(item, row)
            self._style_item(row)
            added += 1
        # 导入后默认选中第一本，用户点「加入队列重建」时一眼知道会处理哪一本。
        if added and not self.file_list.selectedItems():
            self.file_list.setCurrentRow(0)
        self._update_status()

    def remove_selected(self) -> None:
        rows = sorted({i.row() for i in self.file_list.selectedItems()}, reverse=True)
        for row in rows:
            item = self.file_list.takeItem(row)
            path = str(item.data(Qt.UserRole) or "")
            if path in self._paths:
                self._paths.remove(path)
            self._options_by_path.pop(path, None)
        self._update_status()

    def clear_all(self) -> None:
        self.file_list.clear()
        self._paths.clear()
        self._options_by_path.clear()
        self._update_status()

    def _set_status(self, text: str, ok: bool = False) -> None:
        self.status.setText(text)
        p = self._palette_data
        if p:
            color = p["ok"] if ok else p["dim"]
            self.status.setStyleSheet(
                f"color:{color};font-size:12px;background:transparent;border:none;")

    def _update_status(self) -> None:
        n = len(self._paths)
        self.file_stack.setCurrentWidget(self.file_list if n else self.empty_hint)
        selected = self._selected_path()
        if n and selected:
            self._set_status(tr(
                "gui_rule.file_count_selected",
                n=n, title=os.path.basename(selected)))
        elif n:
            self._set_status(tr("gui_rule.select_queue"))
        else:
            self._set_status(tr("gui_rule.empty"))
        for btn in (self.btn_start, self.btn_options, self.btn_remove, self.btn_clear):
            btn.setEnabled(n > 0)

    # ------------------------------------------------------------------ 选项与入队
    def _default_options(self) -> Dict[str, Any]:
        """与下载按钮同源的全局默认选项（不弹窗时直接用这套）。"""
        from ..download_dialog import DownloadDialog
        from ..qimao_core import CHAPTER_TITLE_COLOR, VOLUME_TITLE_COLOR

        gs = self.store
        if gs is None:
            return {}
        # 借 DownloadDialog 的默认参数构造一次（不 exec），拿到 options 结构；
        # 这样 GUI规则与其它内核的默认规则永远同源，不会出现两套默认值。
        probe = DownloadDialog(
            {"title": "", "source": "gui_rule"},
            fmt="epub", fixed_fmt="epub", allow_cover=True,
            template=str(gs.settings_get("filename_template", "{title}") or "{title}"),
            chapter_font=str(gs.settings_get("epub_chapter_font", "builtin:mashan")
                             or "builtin:mashan"),
            volume_font=str(gs.settings_get("epub_volume_font", "builtin:zhimang")
                            or "builtin:zhimang"),
            chapter_color=str(gs.settings_get("epub_chapter_color", CHAPTER_TITLE_COLOR)
                              or CHAPTER_TITLE_COLOR),
            volume_color=str(gs.settings_get("epub_volume_color", VOLUME_TITLE_COLOR)
                             or VOLUME_TITLE_COLOR),
            colorize_dialogue=bool(gs.settings_get("epub_colorize_dialogue", True)),
            smart_art=bool(gs.settings_get("epub_smart_art", True)),
            chapter_hero=bool(gs.settings_get("epub_chapter_hero", False)),
            hero_mode=str(gs.settings_get("epub_hero_mode", "rotate") or "rotate"),
            hero_fixed=str(gs.settings_get("epub_hero_fixed", "") or ""),
            chapter_tail=bool(gs.settings_get("epub_chapter_tail", False)),
            tail_mode=str(gs.settings_get("epub_tail_mode", "rotate") or "rotate"),
            tail_fixed=str(gs.settings_get("epub_tail_fixed", "") or ""),
        )
        try:
            return probe.options()
        finally:
            probe.close()
            probe.deleteLater()

    def open_options(self) -> None:
        """只给当前选中的一本书打开规则设置，保存结果也只作用于这本书。"""
        from PySide6.QtWidgets import QDialog
        from ..download_dialog import DownloadDialog
        from ..gui_rule_epub import extract_epub_cover_file

        path = self._selected_path()
        if not path or path not in self._paths:
            QMessageBox.information(self, tr("common.tip"), tr("gui_rule.select_one"))
            return

        # 已单独设置过这本书时，重新打开要带回它自己的选项/封面；
        # 否则从全局默认开始，保证与常规下载同源。
        base = self._default_options()
        saved = dict(self._options_by_path.get(path) or {})
        opts: Dict[str, Any] = dict(base)
        opts.update(saved)

        initial_cover = str(opts.get("cover_path") or "")
        if not (initial_cover and os.path.isfile(initial_cover)):
            # 原书封面先落到缓存：弹窗头图卡与封面分组直接预览这张图。
            # 只读 ZIP 元信息，不解析正文，所以不会把打开选项变慢。
            try:
                initial_cover = extract_epub_cover_file(path)
            except Exception:  # noqa: BLE001
                initial_cover = ""

        dlg = DownloadDialog(
            {"title": os.path.splitext(os.path.basename(path))[0],
             "source": "gui_rule"},
            fmt="epub", fixed_fmt="epub", allow_cover=True,
            initial_cover_path=initial_cover,
            template=str(opts.get("filename_template") or "{title}"),
            chapter_font=str(opts.get("chapter_font") or "builtin:mashan"),
            volume_font=str(opts.get("volume_font") or "builtin:zhimang"),
            chapter_color=str(opts.get("chapter_color") or ""),
            volume_color=str(opts.get("volume_color") or ""),
            colorize_dialogue=bool(opts.get("colorize_dialogue", True)),
            smart_art=bool(opts.get("smart_art", True)),
            chapter_hero=bool(opts.get("chapter_hero", False)),
            hero_mode=str(opts.get("hero_mode") or "rotate"),
            hero_fixed=str(opts.get("hero_fixed") or ""),
            chapter_tail=bool(opts.get("chapter_tail", False)),
            tail_mode=str(opts.get("tail_mode") or "rotate"),
            tail_fixed=str(opts.get("tail_fixed") or ""),
        )
        if dlg.exec() == QDialog.Accepted:
            self._options_by_path[path] = dlg.options()
            self._update_item_label(path)
            self._set_status(
                tr("gui_rule.options_ready_for",
                   title=os.path.basename(path)), ok=True)

    def start_rebuild(self) -> None:
        """只把当前选中的一本书入队；列表里的其它书保持原样。"""
        queue = getattr(self.mw, "queue_view", None)
        if queue is None:
            QMessageBox.information(self, tr("common.tip"), tr("gui_rule.queue_missing"))
            return

        path = self._selected_path()
        if not path or path not in self._paths:
            QMessageBox.information(self, tr("common.tip"), tr("gui_rule.select_queue"))
            return

        defaults = self._default_options()
        save_dir = self.mw.resolve_save_dir("gui_rule")
        book = {
            "id": path,
            "title": os.path.splitext(os.path.basename(path))[0],
            "author": "",
            "source": "gui_rule",
        }
        # 只用这一本自己的规则；没单独设置过才用全局默认。
        one = dict(defaults)
        one.update(self._options_by_path.get(path) or {})
        one["gui_rule_path"] = path
        queue.add_task(book, save_dir, "epub", options=one)

        # 这本书已入队，清掉它这次的单独配置；其它书的配置保留，方便逐本处理。
        self._options_by_path.pop(path, None)
        self._update_item_label(path)
        self.tabs_to_queue()
        self._set_status(tr("gui_rule.queued_one", title=os.path.basename(path)),
                         ok=True)

    def tabs_to_queue(self) -> None:
        tabs = getattr(self.mw, "tabs", None)
        queue = getattr(self.mw, "queue_view", None)
        if tabs is not None and queue is not None:
            tabs.setCurrentWidget(queue)

    # ------------------------------------------------------------------ 主题
    @staticmethod
    def _style_primary(b: QPushButton, p: dict) -> None:
        b.setStyleSheet(
            f"QPushButton{{background-color:{p['accent']};color:#1a1a1a;border:none;"
            "border-radius:9px;padding:9px 16px;font-weight:bold;font-size:13px;}"
            f"QPushButton:hover{{background-color:{_lighten(p['accent'])};}}"
            "QPushButton:disabled{background-color:#5a5560;color:#ddd;}")
        b.setProperty("accent", "true")

    @staticmethod
    def _style_secondary(b: QPushButton, p: dict) -> None:
        b.setStyleSheet(
            f"QPushButton{{background-color:transparent;color:{p['accent']};"
            f"border:1px solid {p['accent']};border-radius:9px;padding:8px 14px;font-size:12px;}}"
            f"QPushButton:hover{{background-color:{_with_alpha(p['accent'], 40)};}}"
            "QPushButton:disabled{color:#7a7480;border-color:#555;}")
        b.setProperty("accent", "false")

    def _style_item(self, row: Optional[QWidget]) -> None:
        p = self._palette_data
        if row is None or p is None:
            return
        name = row.findChild(QLabel, "grName")
        path = row.findChild(QLabel, "grPath")
        if name is not None:
            name.setStyleSheet(
                f"color:{p['text']};font-size:13px;font-weight:bold;"
                "background:transparent;border:none;")
        if path is not None:
            path.setStyleSheet(
                f"color:{p['dim']};font-size:11px;background:transparent;border:none;")

    def apply_colors(self) -> None:
        """接入主窗口主题刷新链：跟随全局深浅主题与主题色重绘本页。"""
        dark = str(self.store.settings_get("theme_mode", "dark") or "dark") != "light"
        accent = accent_color(str(self.store.settings_get("accent_color", "purple")
                                  or "purple"))
        p = _palette(dark, accent)
        self._palette_data = p
        scroll = modern_scrollbar_qss(dark)

        self.setStyleSheet(
            f"QWidget#guiRulePage{{background-color:{p['page']};}}" + scroll)

        # 渐变 Hero：主色 → 深色，白字
        hero_a = QColor(accent).name()
        hero_b = QColor(accent).darker(155).name()
        self.hero.setStyleSheet(
            f"QFrame#guiRuleHero{{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,"
            f"stop:0 {hero_a},stop:1 {hero_b});border-radius:14px;}}")
        hero_icon = nation_icon("fontaine", "#ffffff", 36)
        if not hero_icon.isNull():
            self.hero_icon.setPixmap(hero_icon.pixmap(36, 36))
        self.hero_title.setStyleSheet(
            "color:#ffffff;font-size:21px;font-weight:700;background:transparent;border:none;")
        self.hero_sub.setStyleSheet(
            "color:rgba(255,255,255,0.88);font-size:12px;background:transparent;border:none;")
        for badge in self.hero_badges:
            badge.setStyleSheet(
                "QLabel#guiRuleBadge{color:#ffffff;background:rgba(255,255,255,0.16);"
                "border-radius:11px;padding:3px 10px;font-size:11px;}")
        self.tip.setStyleSheet(
            f"color:{p['dim']};font-size:12px;background:transparent;border:none;")

        # 分区卡片
        for section in (self.section1, self.section2):
            section.setStyleSheet(
                f"QFrame#guiRuleSection{{background-color:{p['card']};"
                f"border:1px solid {p['line']};border-radius:12px;}}")
        for step in (self.step1, self.step2):
            step.setStyleSheet(
                f"color:{p['accent']};font-size:13px;font-weight:bold;"
                "background:transparent;border:none;")

        # 文件列表 + 空状态
        self.file_list.setStyleSheet(
            f"QListWidget{{background-color:{p['input']};color:{p['text']};"
            f"border:1px solid {p['line']};border-radius:10px;padding:5px;}}"
            "QListWidget::item{border-radius:8px;}"
            f"QListWidget::item:hover{{background-color:{p['hover']};}}"
            f"QListWidget::item:selected{{background-color:{_with_alpha(p['accent'], 64)};}}"
            + scroll)
        self.empty_hint.setStyleSheet(
            f"color:{p['faint']};font-size:13px;background:transparent;border:none;")
        for i in range(self.file_list.count()):
            self._style_item(self.file_list.itemWidget(self.file_list.item(i)))

        # 按钮分级 + 状态
        self._style_primary(self.btn_add, p)
        self._style_primary(self.btn_start, p)
        for b in (self.btn_remove, self.btn_clear, self.btn_options):
            self._style_secondary(b, p)
        self._set_status(self.status.text())

    def retranslate(self) -> None:
        """语言切换后刷新本页文案。"""
        self.hero_title.setText(tr("gui_rule.hero_title"))
        self.hero_sub.setText(tr("gui_rule.hero_sub"))
        for badge, key in zip(self.hero_badges,
                              ("gui_rule.badge_epub", "gui_rule.badge_art",
                               "gui_rule.badge_rules")):
            badge.setText(tr(key))
        self.tip.setText(tr("gui_rule.how"))
        self.step1.setText(tr("gui_rule.step1"))
        self.step2.setText(tr("gui_rule.step2"))
        self.empty_hint.setText(tr("gui_rule.empty_hint"))
        self.btn_add.setText(tr("gui_rule.add"))
        self.btn_remove.setText(tr("gui_rule.remove"))
        self.btn_clear.setText(tr("gui_rule.clear"))
        self.btn_options.setText(tr("gui_rule.options"))
        self.btn_start.setText(tr("gui_rule.start"))
        self._refresh_item_labels()
        self._update_status()
