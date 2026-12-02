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
                    if raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG"):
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
            if vc and (vc.startswith(b"\xff\xd8\xff")
                       or vc.startswith(b"\x89PNG")):
                return vc
        # 2) AI 超分兜底
        hd_path = str(kwargs.get("hd_cover_path", "") or "").strip()
        if hd_path:
            try:
                if os.path.isfile(hd_path):
                    with open(hd_path, "rb") as fh:
                        raw = fh.read()
                    if raw.startswith(b"\xff\xd8\xff") or raw.startswith(b"\x89PNG"):
                        return raw
            except Exception:  # noqa: BLE001
                pass
        # 3) 整本原图兜底
        try:
            cover = source.cover_bytes(str(book_id), session)
            if cover and (cover.startswith(b"\xff\xd8\xff")
                          or cover.startswith(b"\x89PNG")):
                return cover
        except Exception:  # noqa: BLE001
            pass
        return b""

    def _download_volumes(self, book_id, save_path, fmt, progress_cb,
                          kwargs, mode, selected_volumes):
        """哔哩分卷导出（单独适配版）：全书正文只抓一次，按卷切片写出多个文件。

        与文库8分卷导出同构，差异点：
        - 书源用 BiliBookSource，正文由实例缓存保证每章只抓一次网络；
        - 每卷封面优先用目录页该卷的日版封面图，拿不到才用 AI 超分/整本原图兜底；
        - 不强制「图与书一起成功」——哔哩正文内嵌图较少，缺图不阻断出书。

        进度：预取 2→40，N 卷平分 40→99，全部成功后统一 100。
        """
        from gui.qimao_core import build_txt as _build_txt, sanitize_filename
        from gui.datastore import DataStore
        from gui.wenku8_core.wenku8_volumes import (
            group_volumes, select_volumes, volume_filename_template,
            volume_label,
        )

        title = str(kwargs.get("title") or "")
        store = DataStore()

        def opt(key, default=None):
            return kwargs.get(key) or store.settings_get(f"epub_{key}", default)

        chapter_font = opt("chapter_font", "builtin:mashan") or "builtin:mashan"
        volume_font = opt("volume_font", "builtin:zhimang") or "builtin:zhimang"
        chapter_color = opt("chapter_color", "") or ""
        volume_color = opt("volume_color", "") or ""
        colorize = kwargs.get("colorize_dialogue")
        if colorize is None:
            colorize = bool(store.settings_get("epub_colorize_dialogue", True))
        chapter_hero = kwargs.get("chapter_hero")
        if chapter_hero is None:
            chapter_hero = bool(store.settings_get("epub_chapter_hero", False))
        hero_mode = opt("hero_mode", "rotate") or "rotate"
        hero_fixed = opt("hero_fixed", "") or ""
        chapter_tail = kwargs.get("chapter_tail")
        if chapter_tail is None:
            chapter_tail = bool(store.settings_get("epub_chapter_tail", False))
        tail_mode = opt("tail_mode", "rotate") or "rotate"
        tail_fixed = opt("tail_fixed", "") or ""
        smart_art = kwargs.get("smart_art")
        if smart_art is None:
            smart_art = bool(store.settings_get("epub_smart_art", True))

        source = BiliBookSource()
        session = source._session()
        self._apply_speedup(kwargs, source, book_id, session)
        base_tpl = str(kwargs.get("filename_template") or "")

        def _prefetch_progress(done, total):
            if progress_cb is not None and total:
                progress_cb(min(40, 2 + int(done / total * 38)))

        try:
            detail, catalog, _texts = source.prefetch_book(
                book_id, session, on_progress=_prefetch_progress)
        except DownloadCancelled:
            source.close()
            raise
        except Exception as exc:  # noqa: BLE001
            source.close()
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False, message=f"哔哩分卷导出失败（预取正文）: {exc}",
            )

        volumes = group_volumes(catalog)
        chosen = select_volumes(volumes, mode, selected_volumes)
        if not chosen:
            source.close()
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False,
                message="哔哩分卷导出失败：未选择任何卷（请至少勾选一卷）",
            )

        # 分卷产物统一收进「书名/」子目录，与文库8分卷导出行为一致。
        folder_name = sanitize_filename(
            title or str(detail.get("title") or "") or f"book_{book_id}"
        ) or f"book_{book_id}"
        volume_root = os.path.join(save_path, folder_name)
        created_root = not os.path.isdir(volume_root)
        try:
            os.makedirs(volume_root, exist_ok=True)
        except OSError as exc:
            source.close()
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False,
                message=f"哔哩分卷导出失败：无法创建分卷文件夹「{folder_name}」：{exc}",
            )

        n = len(chosen)
        span = 59.0 / n  # 40 → 99
        written: list = []
        failed: list = []
        vol_state: list = [{
            "name": str(v.get("name") or f"第{i + 1}卷"),
            "chapters": int(v.get("count", 0) or 0),
            "progress": 0,
            "status": "waiting",
        } for i, v in enumerate(chosen)]

        def _report(percent: int) -> None:
            if progress_cb is None:
                return
            try:
                progress_cb(percent, volumes=vol_state)
            except TypeError:  # 旧回调签名 progress_cb(p)
                progress_cb(percent)

        for i, vol in enumerate(chosen):
            def _vol_progress(_p, _base=40 + i * span, _span=span, _i=i):
                pct = max(0, min(100, int(_p)))
                vol_state[_i]["progress"] = pct
                vol_state[_i]["status"] = "downloading" if pct < 100 else "done"
                _report(min(99, int(_base + (pct / 100.0) * _span)))

            vol_state[i]["status"] = "downloading"
            vol_state[i]["progress"] = 0
            _report(min(99, int(40 + i * span)))

            # 每卷封面：该卷目录页封面 → AI 超分兜底 → 整本原图兜底
            vol_cover = self._volume_cover_bytes(
                kwargs, source, book_id, session, vol_name=str(vol.get("name") or ""))

            try:
                result = _build_txt(
                    book_id=str(book_id),
                    save_path=volume_root,
                    fmt=fmt,
                    progress_cb=_vol_progress,
                    title_hint=title,
                    author_hint=str(kwargs.get("author") or ""),
                    start_chapter=int(vol["start"]),
                    end_chapter=int(vol["end"]),
                    filename_template=volume_filename_template(base_tpl, vol["name"]),
                    colorize_dialogue=bool(colorize),
                    chapter_font=str(chapter_font or ""),
                    volume_font=str(volume_font or ""),
                    chapter_color=str(chapter_color or ""),
                    volume_color=str(volume_color or ""),
                    chapter_hero=bool(chapter_hero),
                    hero_mode=str(hero_mode),
                    hero_fixed=str(hero_fixed),
                    chapter_tail=bool(chapter_tail),
                    tail_mode=str(tail_mode),
                    tail_fixed=str(tail_fixed),
                    smart_art=bool(smart_art),
                    source=source,
                    cover_bytes=vol_cover,
                )
                written.append({
                    "name": vol["name"],
                    "start": vol["start"],
                    "end": vol["end"],
                    "count": vol["count"],
                    "file_path": result.get("file_path", ""),
                    "chapters": result.get("chapters", 0),
                    "label": volume_label(vol),
                })
                vol_state[i]["progress"] = 100
                vol_state[i]["status"] = "done"
                _report(min(99, int(40 + (i + 1) * span)))
            except DownloadCancelled:
                source.close()
                raise
            except Exception as exc:  # noqa: BLE001
                failed.append(f"{volume_label(vol)}: {exc}")
                vol_state[i]["status"] = "failed"
                vol_state[i]["error"] = str(exc)
                _report(min(99, int(40 + (i + 1) * span)))

        source.close()

        # 任一卷失败即整单失败，清理半成品，避免残缺文件误导用户。
        if failed:
            for _w in written:
                _p = _w.get("file_path", "")
                if not _p:
                    continue
                try:
                    if os.path.isdir(_p):
                        import shutil as _shutil
                        _shutil.rmtree(_p, ignore_errors=True)
                    elif os.path.exists(_p):
                        os.remove(_p)
                except Exception:  # noqa: BLE001
                    pass
            try:
                if created_root:
                    import shutil as _shutil
                    _shutil.rmtree(volume_root, ignore_errors=True)
                elif os.path.isdir(volume_root) and not os.listdir(volume_root):
                    os.rmdir(volume_root)
            except Exception:  # noqa: BLE001
                pass
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False,
                message=("哔哩下载失败：共 " + f"{len(failed)} 卷未成功（"
                         + "；".join(failed[:3]) + "）"),
                extra={"volume_failures": failed,
                       "volumes_written_discarded": len(written),
                       "volumes_progress": vol_state},
            )
        if not written:
            return DownloadResult(
                book_id=str(book_id), title=title or f"book_{book_id}",
                success=False, message="哔哩分卷导出失败：所有卷均未写出",
            )
        if progress_cb is not None:
            progress_cb(100)

        total_chapters = sum(int(v.get("count", 0)) for v in written)
        fmt_label = {"txt": "TXT", "chapter": "分章TXT", "epub": "EPUB"}.get(fmt, fmt)
        msg = (f"已按卷导出 {len(written)} 卷，共 {total_chapters} 章"
               f"（{fmt_label}·哔哩，算法还原+浏览器兜底）→ 文件夹：{folder_name}")
        return DownloadResult(
            book_id=str(book_id),
            title=title or str(detail.get("title") or f"book_{book_id}"),
            success=True,
            file_path=written[0].get("file_path", ""),
            message=msg,
            extra={
                "chapters": total_chapters,
                "total": len(catalog),
                "format": fmt,
                "real": True,
                "source": "bilinovel",
                "volume_mode": mode,
                "output_dir": volume_root,
                "volumes": written,
                "volumes_progress": vol_state,
                "volume_failures": [],
                "images_failed": 0,
                "author": str(detail.get("author") or kwargs.get("author") or ""),
            },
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
