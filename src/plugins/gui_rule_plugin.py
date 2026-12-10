"""GUI规则内核插件。

把「外部导入的乱 EPUB」交给本项目统一的 EPUB 渲染器重建：
字体、对话高亮、章首题图、章末尾图、标题颜色、智能选题、层级目录
全部由 build_txt 按 GUI 规则重新注入；外部书的样式/题图/尾图一律丢弃。

只做 EPUB：无论调用方传什么 fmt，本内核都强制输出 EPUB。
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from gui.plugin.base import (
    Plugin, PluginMeta, DownloaderBase, DownloadResult, DownloadCancelled,
    declare_nav,
)


class GuiRuleDownloader(DownloaderBase):
    """GUI规则重建内核：本地 EPUB → 统一 EPUB。"""

    name = "GUI规则内核"
    source_key = "gui_rule"
    priority = 60  # 精确按 source_key 匹配，priority 只在同一本书多个内核都 supports 时才起作用

    def supports(self, book_info: Dict[str, Any]) -> bool:
        return str((book_info or {}).get("source", "") or "").strip().lower() == "gui_rule"

    def download(self, book_id, save_path, fmt="txt", progress_cb=None, **kwargs):
        from gui.datastore import DataStore
        from gui.gui_rule_epub import parse_external_epub
        from gui.image_sniff import is_image_bytes
        from gui.qimao_core import build_txt
        from gui.volume_export import collect_epub_options

        epub_path = str(kwargs.get("gui_rule_path") or book_id or "")
        title = str(kwargs.get("title") or os.path.splitext(
            os.path.basename(epub_path))[0] or "未命名")
        author = str(kwargs.get("author") or "")

        try:
            source = parse_external_epub(epub_path)
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            return DownloadResult(
                book_id=str(book_id), title=title, success=False,
                message=f"GUI规则解析外部 EPUB 失败：{exc}",
            )

        # 本次重建指定的封面图：读到字节后作为 cover_bytes 的最高优先级，
        # build_txt 内部 _is_cover_image 校验后 set_cover，失败自动回退原书封面。
        cover = source.cover_bytes
        cover_path = str(kwargs.get("cover_path") or "")
        if cover_path and os.path.isfile(cover_path):
            try:
                with open(cover_path, "rb") as fh:
                    chosen = fh.read()
                # 统一走 gui.image_sniff（原先这里手写了 JPEG/PNG/GIF/WEBP 四种
                # 魔数，与 build_txt 内部的校验实现不同步：那边支持 AVIF/BMP 等）
                if is_image_bytes(chosen):
                    cover = chosen
            except Exception:  # noqa: BLE001
                pass

        # EPUB 排版选项统一由 volume_export.collect_epub_options 收敛，
        # 不再在这里手抄一份 opt(...) —— 那份手抄版曾与下载插件逐项不同步。
        build_kwargs = collect_epub_options(kwargs, DataStore())
        build_kwargs.update(
            book_id=str(book_id or epub_path),
            save_path=save_path,
            fmt="epub",  # 只做 EPUB，与 TXT 无关
            progress_cb=progress_cb,
            title_hint=title,
            author_hint=author or source._author,
            start_chapter=int(kwargs.get("start_chapter") or 0),
            end_chapter=int(kwargs.get("end_chapter") or 0),
            filename_template=str(kwargs.get("filename_template") or "{title}"),
            source=source,
            cover_bytes=cover,
        )
        try:
            result = build_txt(**build_kwargs)
        except DownloadCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            return DownloadResult(
                book_id=str(book_id), title=title, success=False,
                message=f"GUI规则重建失败：{exc}",
            )

        total = result.get("total") or result.get("chapters") or source.chapter_count
        return DownloadResult(
            book_id=str(book_id),
            title=result["title"],
            success=True,
            file_path=result["file_path"],
            message=(f"GUI规则重建完成：《{result['title']}》"
                     f"{result['chapters']}/{total} 章（EPUB）"),
            extra={
                "chapters": result["chapters"],
                "total": total,
                "format": "epub",
                "real": True,
                "source": "gui_rule",
                "author": str(result.get("author") or author),
                "images_failed": 0,
                "gui_rule": True,
            },
        )


class GuiRulePlugin(Plugin):
    meta = PluginMeta(
        name="GUI规则",
        version="1.0.0",
        author="WorkBuddy",
        description="把外部导入的乱 EPUB 用本软件的 EPUB 规则（字体/高亮/题图尾图/配色）重新生成",
        enabled=True,
    )

    def on_load(self, manager) -> None:
        pass

    def provide_downloader(self):
        return GuiRuleDownloader()

    def register_tabs(self, main_window):
        """注册左侧导航独立页「GUI规则」。"""
        from gui.views.gui_rule_view import GuiRuleView

        view = GuiRuleView(main_window)
        view.setWindowTitle("GUI规则")
        declare_nav(view, "nav.gui_rule", "✨")
        main_window.gui_rule_view = view
        self.log("GUI规则页已接入导航")
        return [view]
