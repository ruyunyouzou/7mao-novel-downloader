# -*- coding: utf-8 -*-
"""通用阅读书源内核插件。

用户自行导入阅读（Legado）书源 JSON，插件提供：
1. 书源管理：本地文件 / URL 导入、启用/停用、删除；
2. 书源搜索：用导入的规则搜索书籍，结果可直接加入主程序下载队列；
3. 下载内核：把书源包装成宿主 BookSource，复用 build_txt 的
   TXT / 分章TXT / EPUB 导出、题图尾图、字体与文件名模板等全部能力。

不预置任何第三方站点书源；规则解析实现在 vendor/legado_lite，
只依赖项目已有的 bs4 / lxml / requests。
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

import requests
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPushButton,
    QVBoxLayout, QWidget, QInputDialog,
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui.plugin.base import (
    Plugin, PluginMeta, DownloaderBase, DownloadResult, DownloadCancelled,
)
from gui.datastore import DataStore
from plugins.vendor.legado_lite import RuleEngine, SourceStore, LegadoBookSource

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))


class LegadoDownloader(DownloaderBase):
    """通用阅读书源下载内核。"""

    name = "阅读书源内核（通用）"
    source_key = "legado"
    priority = 40  # 低于文库8，高于通用兜底；按 source 精确匹配不会串书

    def supports(self, book_info: Dict[str, Any]) -> bool:
        return str((book_info or {}).get("source", "") or "") == "legado"

    def download(self, book_id, save_path, fmt="txt", progress_cb=None, **kwargs):
        from gui.qimao_core import build_txt
        from gui.datastore import DataStore

        store = DataStore()
        source_store = SourceStore(store)
        source_name = str(kwargs.get("legado_source") or "")
        item = source_store.get(source_name) if source_name else None
        if item is None:
            enabled = source_store.enabled()
            item = enabled[0] if enabled else None
        if item is None:
            return DownloadResult(
                book_id=str(book_id), title=str(kwargs.get("title") or "未知书名"),
                success=False, message="没有可用的阅读书源，请先在「阅读书源」页导入书源 JSON",
            )

        def opt(key: str, default=None):
            return kwargs.get(key) or store.settings_get(f"epub_{key}", default)

        title = str(kwargs.get("title") or "")
        author = str(kwargs.get("author") or "")
        source = LegadoBookSource(item.get("data") or {})
        session = requests.Session()
        try:
            cover = source.cover_bytes(str(book_id), session)
            result = build_txt(
                book_id=str(book_id),
                save_path=save_path,
                fmt=fmt,
                progress_cb=progress_cb,
                title_hint=title,
                author_hint=author,
                start_chapter=int(kwargs.get("start_chapter") or 0),
                end_chapter=int(kwargs.get("end_chapter") or 0),
                filename_template=str(kwargs.get("filename_template") or ""),
                colorize_dialogue=bool(kwargs.get(
                    "colorize_dialogue",
                    store.settings_get("epub_colorize_dialogue", True))),
                chapter_font=str(opt("chapter_font", "builtin:mashan") or "builtin:mashan"),
                volume_font=str(opt("volume_font", "builtin:zhimang") or "builtin:zhimang"),
                chapter_color=str(opt("chapter_color", "") or ""),
                volume_color=str(opt("volume_color", "") or ""),
                chapter_hero=kwargs.get("chapter_hero"),
                hero_mode=str(kwargs.get("hero_mode") or opt("hero_mode", "rotate") or "rotate"),
                hero_fixed=str(kwargs.get("hero_fixed") or opt("hero_fixed", "") or ""),
                chapter_tail=kwargs.get("chapter_tail"),
                tail_mode=str(kwargs.get("tail_mode") or opt("tail_mode", "rotate") or "rotate"),
                tail_fixed=str(kwargs.get("tail_fixed") or opt("tail_fixed", "") or ""),
                smart_art=kwargs.get("smart_art"),
                source=source,
                cover_bytes=cover,
            )
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False, message=f"阅读书源下载失败：{exc}",
            )

        fmt_label = {"txt": "TXT", "chapter": "分章TXT", "epub": "EPUB"}.get(fmt, fmt)
        return DownloadResult(
            book_id=str(book_id),
            title=result["title"],
            success=True,
            file_path=result["file_path"],
            message=(f"已下载《{result['title']}》{result['chapters']}/{result.get('total', result['chapters'])} 章"
                     f"（{fmt_label}·阅读书源）"),
            extra={
                "chapters": result["chapters"],
                "total": result.get("total", result["chapters"]),
                "format": fmt,
                "real": True,
                "source": "legado",
                "author": str(result.get("author") or ""),
                "images_failed": 0,
            },
        )


class _SearchWorker(QThread):
    """书源搜索后台线程，避免阻塞 UI。"""

    done = Signal(object, str)  # (results, error)

    def __init__(self, source_data: Dict[str, Any], key: str, parent=None) -> None:
        super().__init__(parent)
        self.source_data = source_data
        self.key = key

    def run(self) -> None:
        try:
            from plugins.vendor.legado_lite import LegadoBookSource
            source = LegadoBookSource(self.source_data)
            engine = source.engine
            url, opts = engine.search_url(self.key, 1)
            resp = requests.get(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 Chrome/120.0 Safari/537.36",
                **(opts.get("headers") or {}),
            }, timeout=20)
            resp.raise_for_status()
            html = resp.content.decode(
                str(opts.get("charset") or resp.encoding or "utf-8"), errors="replace")
            rules = self.source_data.get("ruleSearch") or {}
            nodes = source._list_nodes(rules.get("bookList"), html)
            results: List[Dict[str, Any]] = []
            for node in nodes:
                name = engine.eval_field(rules.get("name"), node)
                book_url = engine.eval_field(rules.get("bookUrl"), node)
                if hasattr(node, "get") and not book_url:
                    book_url = str(node.get("href") or "")
                if not name or not book_url:
                    continue
                if not book_url.startswith("http"):
                    from urllib.parse import urljoin
                    book_url = urljoin(str(self.source_data.get("bookSourceUrl") or ""), book_url)
                results.append({
                    "id": book_url,
                    "title": name,
                    "author": engine.eval_field(rules.get("author"), node),
                    "cover": engine.eval_field(rules.get("coverUrl"), node),
                    "source": "legado",
                })
            if not results:
                self.done.emit([], "没有搜到结果，可能是书源已失效或关键词不匹配")
            else:
                self.done.emit(results, "")
        except Exception as exc:  # noqa: BLE001
            self.done.emit([], f"搜索失败：{exc}")


class LegadoSourcePage(QWidget):
    """插件页：书源管理 + 搜索 + 入队。"""

    def __init__(self, main_window, parent=None) -> None:
        super().__init__(parent)
        self.mw = main_window
        self.store = SourceStore(DataStore())
        self.setWindowTitle("阅读书源")
        self._worker: Optional[_SearchWorker] = None
        self._results: List[Dict[str, Any]] = []
        self._build_ui()
        self._reload_sources()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        tip = QLabel(
            "导入阅读（Legado）书源 JSON 后，可搜索书籍并加入下载队列；"
            "下载复用本软件现有的 TXT / EPUB 导出与全部美化设置。")
        tip.setWordWrap(True)
        root.addWidget(tip)

        # ---- 书源管理
        src_row = QHBoxLayout()
        self.source_list = QListWidget()
        self.source_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.source_list.currentRowChanged.connect(self._on_source_changed)
        src_row.addWidget(self.source_list, 4)

        src_btns = QVBoxLayout()
        self.btn_file = QPushButton("导入本地 JSON")
        self.btn_url = QPushButton("从 URL 导入")
        self.btn_toggle = QPushButton("启用/停用")
        self.btn_remove = QPushButton("删除书源")
        for btn in (self.btn_file, self.btn_url, self.btn_toggle, self.btn_remove):
            btn.setObjectName("legadoBtn")
            src_btns.addWidget(btn)
        self.btn_file.clicked.connect(self._import_file)
        self.btn_url.clicked.connect(self._import_url)
        self.btn_toggle.clicked.connect(self._toggle_source)
        self.btn_remove.clicked.connect(self._remove_source)
        src_row.addLayout(src_btns, 1)
        root.addLayout(src_row, 2)

        # ---- 搜索
        search_row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText("输入书名关键词")
        self.btn_search = QPushButton("搜索")
        self.btn_search.setObjectName("legadoBtn")
        self.btn_search.clicked.connect(self._do_search)
        search_row.addWidget(self.key_edit, 1)
        search_row.addWidget(self.btn_search)
        root.addLayout(search_row)

        self.result_list = QListWidget()
        self.result_list.setSelectionMode(QAbstractItemView.SingleSelection)
        root.addWidget(self.result_list, 3)

        # ---- 下载
        dl_row = QHBoxLayout()
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItems(["TXT", "EPUB", "分章TXT"])
        self.btn_download = QPushButton("加入下载队列")
        self.btn_download.setObjectName("legadoBtn")
        self.btn_download.clicked.connect(self._enqueue)
        dl_row.addWidget(QLabel("格式"))
        dl_row.addWidget(self.fmt_combo)
        dl_row.addWidget(self.btn_download, 1)
        root.addLayout(dl_row)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        self.setStyleSheet("""
            QPushButton#legadoBtn{padding:6px 10px;border-radius:6px;}
            QLineEdit{padding:6px 8px;border-radius:6px;}
        """)

    # ---------------------------------------------------------------- 书源

    def _reload_sources(self) -> None:
        self.source_list.clear()
        for item in self.store.all():
            flag = "启用" if item.get("enabled", True) else "停用"
            text = f"{item.get('name')}  [{flag}]  {item.get('origin','')}"
            lw = QListWidgetItem(text)
            lw.setData(Qt.UserRole, item.get("name"))
            self.source_list.addItem(lw)
        self._on_source_changed()

    def _current_source(self) -> Optional[Dict[str, Any]]:
        item = self.source_list.currentItem()
        return self.store.get(str(item.data(Qt.UserRole))) if item else None

    def _on_source_changed(self) -> None:
        src = self._current_source()
        self.btn_toggle.setEnabled(src is not None)
        self.btn_remove.setEnabled(src is not None)
        self.key_edit.setEnabled(src is not None)
        self.btn_search.setEnabled(src is not None)

    def _load_json(self, text: str, origin: str) -> None:
        try:
            stat = self.store.add_json(text, origin)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导入失败", f"书源 JSON 解析失败：{exc}")
            return
        self._reload_sources()
        self.status.setText(
            f"导入完成：新增 {len(stat['added'])} 个，跳过 {len(stat['skipped'])} 个"
            f"（同名书源不会覆盖）")

    def _import_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择阅读书源 JSON", "", "JSON 文件 (*.json);;所有文件 (*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "读取失败", str(exc))
            return
        self._load_json(text, os.path.basename(path))

    def _import_url(self) -> None:
        url, ok = QInputDialog.getText(self, "从 URL 导入书源", "书源 JSON 订阅地址：")
        if not ok or not url.strip():
            return
        try:
            resp = requests.get(url.strip(), timeout=20)
            resp.raise_for_status()
            self._load_json(resp.text, url.strip())
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导入失败", f"无法获取书源：{exc}")

    def _toggle_source(self) -> None:
        src = self._current_source()
        if src:
            self.store.set_enabled(str(src["name"]), not src.get("enabled", True))
            self._reload_sources()

    def _remove_source(self) -> None:
        src = self._current_source()
        if not src:
            return
        if QMessageBox.question(self, "确认删除", f"删除书源「{src['name']}」？") \
                == QMessageBox.Yes:
            self.store.remove(str(src["name"]))
            self._reload_sources()

    # ---------------------------------------------------------------- 搜索

    def _do_search(self) -> None:
        src = self._current_source()
        key = self.key_edit.text().strip()
        if not src or not key:
            return
        if self._worker and self._worker.isRunning():
            return
        self.status.setText("正在搜索…")
        self.result_list.clear()
        self._results = []
        self.btn_search.setEnabled(False)
        self._worker = _SearchWorker(src.get("data") or {}, key, self)
        self._worker.done.connect(self._on_search_done)
        self._worker.start()

    def _on_search_done(self, results: List[Dict], error: str) -> None:
        self.btn_search.setEnabled(True)
        self._results = results or []
        self.status.setText(error or f"找到 {len(self._results)} 本书")
        for book in self._results:
            author = str(book.get("author") or "")
            text = f"{book['title']}" + (f"  — {author}" if author else "")
            lw = QListWidgetItem(text)
            lw.setData(Qt.UserRole, book)
            self.result_list.addItem(lw)

    # ---------------------------------------------------------------- 下载

    def _enqueue(self) -> None:
        item = self.result_list.currentItem()
        src = self._current_source()
        if not item or not src:
            QMessageBox.information(self, "提示", "请先搜索并选中一本书")
            return
        book = dict(item.data(Qt.UserRole) or {})
        book["legado_source"] = str(src["name"])
        fmt_key = {"TXT": "txt", "EPUB": "epub", "分章TXT": "chapter"}.get(
            self.fmt_combo.currentText(), "txt")
        mw = self.mw
        queue = getattr(mw, "queue_view", None)
        if queue is None:
            QMessageBox.information(self, "提示", "下载队列尚未就绪")
            return
        save_dir = mw.resolve_save_dir("legado")
        queue.add_task(book, save_dir, fmt_key, options={"legado_source": src["name"]})
        self.status.setText(f"已加入下载队列：《{book.get('title')}》（{fmt_key.upper()}）")


class LegadoSourcePlugin(Plugin):
    meta = PluginMeta(
        name="阅读书源内核",
        version="1.0.0",
        author="WorkBuddy",
        description="导入阅读书源 JSON，搜索并下载日轻等站点书籍，复用现有导出美化",
        enabled=True,
    )

    def on_load(self, manager) -> None:
        self.log("阅读书源内核已就绪（用户自行导入书源）")

    def provide_downloader(self):
        return LegadoDownloader()

    def register_tabs(self, main_window):
        return [LegadoSourcePage(main_window)]
