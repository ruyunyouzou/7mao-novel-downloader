# -*- coding: utf-8 -*-
"""哔哩轻小说下载内核插件（融合 packer 算法 + bestnite 兜底）。

内核实现在 src/gui/bili_core/，本文件是薄适配层：把 BiliBookSource 交给
qimao_core.build_txt 复用全部导出能力（TXT / 分章 / EPUB、章节范围、
文件名模板、题图尾图、字体颜色、对话着色）。

书源标识 source="bilinovel"，下载时 book_id 传小说 ID 或链接均可。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui.plugin.base import (
    Plugin, PluginMeta, DownloaderBase, DownloadResult, DownloadCancelled,
)
from gui.bili_core import BiliBookSource


class BiliNovelDownloader(DownloaderBase):
    name = "哔哩轻小说内核（算法+浏览器）"
    source_key = "bilinovel"
    priority = 45

    def supports(self, book_info):
        source = str((book_info or {}).get("source", "") or "").lower()
        return source in ("bilinovel", "bili", "linovelib", "哔哩轻小说")

    def download(self, book_id, save_path, fmt="txt", progress_cb=None, **kwargs):
        from gui.qimao_core import build_txt
        from gui.datastore import DataStore

        store = DataStore()
        title = str(kwargs.get("title") or "")

        def opt(key, default=None):
            return kwargs.get(key) or store.settings_get(f"epub_{key}", default)

        source = BiliBookSource()
        session = source._session()
        try:
            cover = source.cover_bytes(str(book_id), session)
            result = build_txt(
                book_id=str(book_id),
                save_path=save_path,
                fmt=fmt,
                progress_cb=progress_cb,
                title_hint=title,
                author_hint=str(kwargs.get("author") or ""),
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
            source.close()
            raise
        except Exception as exc:  # noqa: BLE001
            source.close()
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False, message=f"哔哩轻小说下载失败：{exc}",
            )
        source.close()

        fmt_label = {"txt": "TXT", "chapter": "分章TXT", "epub": "EPUB"}.get(fmt, fmt)
        return DownloadResult(
            book_id=str(book_id),
            title=result["title"],
            success=True,
            file_path=result["file_path"],
            message=(f"已下载《{result['title']}》{result['chapters']}/{result.get('total', result['chapters'])} 章"
                     f"（{fmt_label}·哔哩，算法还原+浏览器兜底）"),
            extra={
                "chapters": result["chapters"],
                "total": result.get("total", result["chapters"]),
                "format": fmt,
                "real": True,
                "source": "bilinovel",
                "author": str(result.get("author") or ""),
                "images_failed": 0,
            },
        )


class BiliNovelDownloaderPlugin(Plugin):
    meta = PluginMeta(
        name="哔哩轻小说下载内核",
        version="1.0.0",
        author="WorkBuddy（融合 packer + bestnite）",
        description="LCG 段落还原 + Playwright 兜底，复用现有 EPUB/TXT 导出美化",
        enabled=True,
    )

    def on_load(self, manager):
        self.log("哔哩轻小说内核已就绪（算法还原 + 浏览器兜底）")

    def provide_downloader(self):
        return BiliNovelDownloader()
