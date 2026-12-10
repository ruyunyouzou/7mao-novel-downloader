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
from gui.image_sniff import is_image_bytes as _sniff_is_image_bytes
from gui.qimao_core import sanitize_filename
from gui.volume_export import VolumeExportSpec, export_volumes
from gui.wenku8_core import wenku8_volumes as _volumes_api


class BiliNovelDownloader(DownloaderBase):
    name = "哔哩轻小说内核（算法+浏览器）"
    source_key = "bilinovel"
    priority = 45

    def supports(self, book_info):
        source = str((book_info or {}).get("source", "") or "").lower()
        return source in ("bilinovel", "bili", "linovelib", "哔哩轻小说")

    @staticmethod
    def _apply_speedup(kwargs, source, book_id, session) -> None:
        """把任务级「提速」控制器接到本次下载的 source 上。

        仅当任务卡片开启提速时 kwargs 才带控制器；未开启则完全不介入，
        限流器保持内核原值。控制器异常一律吞掉，绝不影响下载成功。
        """
        ctrl = kwargs.get("speedup_controller")
        if ctrl is None:
            return
        try:
            from gui.bili_core import speedup as S
            source.attach_speedup(ctrl, fresh_run=True)
            if getattr(ctrl, "enabled", False):
                mode = getattr(ctrl, "mode", S.MODE_SAFE)
                # 只下载少量章节时，探测开销大于收益：直接套该档下限，
                # 429 回退兜底照常生效，避免小任务反而变慢。
                start = int(kwargs.get("start_chapter") or 0)
                end = int(kwargs.get("end_chapter") or 0)
                count = (end - start + 1) if (start and end and end >= start) else end
                if 0 < count < 10:
                    floor = S.RAGE_GAP if mode == S.MODE_RAGE else S.SAFE_GAP
                    ctrl.probe_and_enable(lambda: floor)
                else:
                    gaps = ctrl.probe_gaps() or S.PROBE_GAPS[S.MODE_SAFE]
                    ctrl.probe_and_enable(
                        lambda: S.probe_bili_tolerance(
                            source, session, book_id, gaps=gaps,
                            per_gap=S.PROBE_PER_GAP))
        except Exception:  # noqa: BLE001 - 提速是增强项，失败必须回退原速
            pass

    @staticmethod
    def _hd_cover_bytes(kwargs, source, book_id, session) -> bytes:
        """取本次下载的封面字节：优先 AI 超分后的本地图，否则源站封面。

        与整本下载共用同一套封面高清化逻辑，分卷导出时每卷都用这张清晰封面。
        """
        cover = b""
        try:
            cover = source.cover_bytes(str(book_id), session)
        except Exception:  # noqa: BLE001 - 封面失败不影响下载
            pass
        hd_path = str(kwargs.get("hd_cover_path", "") or "").strip()
        if hd_path:
            try:
                if os.path.isfile(hd_path):
                    with open(hd_path, "rb") as fh:
                        raw = fh.read()
                    if _sniff_is_image_bytes(raw):
                        cover = raw
            except Exception:  # noqa: BLE001 - 封面失败不影响下载
                pass
        return cover

    @staticmethod
    def _volume_cover_bytes(kwargs, source, book_id, session,
                            vol_name: str = "") -> bytes:
        """分卷导出每卷封面，优先级：该卷目录页封面 → AI 超分兜底 → 整本原图。

        - 每卷是独立的一「本书」，站点目录页每卷都有独立日版封面
          （volume-cover），这是首选；
        - 该卷封面拿不到时，用用户 AI 超分结果兜底；
        - 仍拿不到则回整本原封面（build_txt 也会再兜底详情页小图）。
        整本下载的封面逻辑（_hd_cover_bytes）不受影响。
        """
        # 1) 该卷自己的封面（目录页 volume-cover）
        if hasattr(source, "volume_cover_bytes"):
            vc = source.volume_cover_bytes(vol_name)
            if vc and _sniff_is_image_bytes(vc):
                return vc
        # 2) AI 超分兜底
        hd_path = str(kwargs.get("hd_cover_path", "") or "").strip()
        if hd_path:
            try:
                if os.path.isfile(hd_path):
                    with open(hd_path, "rb") as fh:
                        raw = fh.read()
                    if _sniff_is_image_bytes(raw):
                        return raw
            except Exception:  # noqa: BLE001
                pass
        # 3) 整本原图兜底
        try:
            cover = source.cover_bytes(str(book_id), session)
            if cover and _sniff_is_image_bytes(cover):
                return cover
        except Exception:  # noqa: BLE001
            pass
        return b""

    def _download_volumes(self, book_id, save_path, fmt, progress_cb,
                          kwargs, mode, selected_volumes):
        """按卷导出（哔哩）：书源差异塞进 VolumeExportSpec，骨架交给公共引擎。

        重构前与文库8插件 77% 雷同（264 行 / 240 行、逐字相同 195 行），
        差异只有：会话来源、提速预处理、卷封面取法、缺图不阻断、文案。
        """
        return export_volumes(
            self._volume_spec(kwargs),
            book_id=book_id, save_path=save_path, fmt=fmt,
            progress_cb=progress_cb, kwargs=kwargs,
            mode=mode, selected_volumes=selected_volumes,
            download_result_cls=DownloadResult,
            download_cancelled_cls=DownloadCancelled,
            sanitize_filename=sanitize_filename,
            volumes_api=_volumes_api,
        )

    def _volume_spec(self, kwargs):
        """哔哩与文库8分卷导出的真实差异（仅这 6 点）。"""
        def _make():
            return BiliBookSource()

        return VolumeExportSpec(
            source_key="bilinovel",
            source_name="哔哩",
            success_note="，算法还原+浏览器兜底",
            fail_prefix="哔哩",
            strict_images=False,  # 哔哩正文内嵌图较少，缺图不阻断出书
            volume_fail_note="",
            cover_kwarg="cover_bytes",
            make_source=_make,
            session_of=lambda src: src._session(),
            prepare=lambda src, bid, sess: self._apply_speedup(
                kwargs, src, bid, sess),
            close_source=lambda src: src.close(),
            # 每卷封面：该卷目录页封面 → AI 超分兜底 → 整本原图兜底
            volume_cover=lambda src, vol, texts, bid: self._volume_cover_bytes(
                kwargs, src, bid, src._session(),
                vol_name=str(vol.get("name") or "")) or None,
        )


    def download(self, book_id, save_path, fmt="txt", progress_cb=None, **kwargs):
        # 分卷导出：哔哩插件内部分支（与文库8同构的单独适配版）。
        volume_mode = str(kwargs.get("volume_mode", "") or "whole")
        selected_volumes = kwargs.get("selected_volumes") or []
        if volume_mode in ("per_volume", "selected"):
            return self._download_volumes(
                book_id, save_path, fmt, progress_cb,
                kwargs, volume_mode, selected_volumes,
            )

        from gui.qimao_core import build_txt
        from gui.datastore import DataStore

        store = DataStore()
        title = str(kwargs.get("title") or "")

        def opt(key, default=None):
            return kwargs.get(key) or store.settings_get(f"epub_{key}", default)

        source = BiliBookSource()
        session = source._session()
        self._apply_speedup(kwargs, source, book_id, session)
        try:
            cover = self._hd_cover_bytes(kwargs, source, book_id, session)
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
