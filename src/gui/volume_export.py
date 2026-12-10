"""分卷导出的公共引擎（文库8 / 哔哩共用）。

背景
====
文库8 与哔哩两个插件原本各有一份 240~264 行的 ``_download_volumes``，
``difflib`` 实测相似度 77%（去掉书源名字后 80.2%），逐字相同 195 行。
两份实现只在 **6 个点** 上有真实差异，其余（预取进度 2→40、按卷平分 40→99、
逐卷进度明细、失败清理半成品、书名子目录、结果字段组装）完全一样。
任何一处修 bug 都要改两遍、漏一遍就是「一个书源好了另一个还是坏的」。
本模块把这 94% 的骨架收敛成一处，差异通过 :class:`VolumeExportSpec` 声明。

分工
====
- 引擎负责：预取 → 分卷分组/挑选 → 严格缺图校验（可选）→ 书名子目录 →
  逐卷渲染循环（进度与失败记录）→ 失败清理 → 结果组装。
- 书源适配器负责：`make_source()` / `session_of()` / `volume_cover()` /
  `missing_images()` / `close_source()` / `prepare()` / 文案与行为开关。

行为契约（与重构前的两份实现逐条对齐，不得改变）
================================================
1. 预取进度映射 ``min(40, 2 + int(done / total * 38))``；
2. 每卷进度 ``40 + i*span``，``span = 59.0 / n``，卷内最高报到 99；
3. ``progress_cb`` 支持旧签名：传 ``volumes=`` 抛 TypeError 时回退单参调用；
4. 任一卷失败 → 整单 ``success=False``，删除已写出的文件；
   文件夹本次新建则整个删，原本已存在只删空文件夹（绝不碰用户旧文件）；
5. ``kwargs`` 未显式给出的 EPUB 选项回落 ``store.settings_get("epub_xxx")``；
6. 成功结果的 ``extra`` 字段固定含 ``volumes`` / ``volumes_progress`` /
   ``output_dir`` 等，队列卡片的可收缩逐卷面板依赖它。
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from .datastore import DataStore


@dataclass
class VolumeExportSpec:
    """一个书源做分卷导出时需要的差异点声明。

    所有字段都对应重构前两份实现里真实存在的差异，没有一个是「预留」。
    """

    #: 书源 key，写进结果 ``extra["source"]``（如 "wenku8" / "bilinovel"）
    source_key: str
    #: 书源显示名，用在失败/成功提示里（如 "文库8" / "哔哩"）
    source_name: str
    #: 成功提示里的括号补充（如 "，含全部插图" / "，算法还原+浏览器兜底"）
    success_note: str = ""
    #: 失败提示前缀「{失败前缀}下载失败：…」
    fail_prefix: str = ""
    #: 是否开启「图和书必须一起成功」的严格缺图校验（文库8 开、哔哩关）
    strict_images: bool = False
    #: 严格校验失败时的说明补充（仅 strictly_images=True 时有意义）
    strict_note: str = ""
    #: 每卷封面写进 build_txt 的参数名（文库8 cover_override / 哔哩 cover_bytes）
    cover_kwarg: str = "cover_override"
    #: 逐卷失败提示里附加的语义说明（文库8 需要强调「图与书必须一起成功」）
    volume_fail_note: str = ""

    # ---- 书源适配回调 ----
    #: 建书源实例：``() -> source``
    make_source: Optional[Callable[[], Any]] = None
    #: 取本次用的 session：``(source) -> session``
    session_of: Optional[Callable[[Any], Any]] = None
    #: 预处理（如哔哩提速）：``(source, book_id, session)``
    prepare: Optional[Callable[[Any, Any, Any], None]] = None
    #: 收尾（如哔哩关会话）：``(source)``
    close_source: Optional[Callable[[Any], None]] = None
    #: 每卷封面：``(source, vol, texts, book_id) -> Optional[bytes]``
    volume_cover: Optional[Callable[[Any, Dict[str, Any], Sequence[str], str], Optional[bytes]]] = None
    #: 缺图校验：``(source, texts) -> List[str]``
    missing_images: Optional[Callable[[Any, Sequence[str]], List[str]]] = None

    # ---- 文案模板 ----
    #: 预取失败：``{name}`` 会被换成 source_name
    msg_prefetch_fail: str = "{name}分卷导出失败（预取正文）: {exc}"
    msg_no_volume: str = "{name}分卷导出失败：未选择任何卷（请至少勾选一卷）"
    msg_mkdir_fail: str = "{name}分卷导出失败：无法创建分卷文件夹「{folder}」：{exc}"
    msg_nothing_written: str = "{name}分卷导出失败：所有卷均未写出"


def _build_txt_callable() -> Callable[..., Dict[str, Any]]:
    """惰性解析 ``gui.qimao_core.build_txt``。

    必须在调用时解析而不是模块导入时绑定：单元测试会用
    ``monkeypatch.setattr(gui.qimao_core, "build_txt", fake)`` 替换，
    若在 import 期就把函数对象绑进本模块，补丁永远不会生效
    （原始实现是在插件方法体内 ``from gui.qimao_core import build_txt``，
    天然支持打补丁——重构时必须保留这个行为）。
    """
    from . import qimao_core

    return qimao_core.build_txt


def _opt(kwargs: Dict[str, Any], store: DataStore, key: str, default: Any) -> Any:
    """读 EPUB 选项：显式 kwargs 优先，其次持久化设置，最后默认值。"""
    return kwargs.get(key) or store.settings_get(f"epub_{key}", default)


def _bool_opt(kwargs: Dict[str, Any], store: DataStore, key: str,
              default: bool) -> Optional[bool]:
    """读布尔 EPUB 选项，**未指定时返回 None**（不替调用方决定）。

    关键：``build_txt`` 用 ``None`` 表示"调用方没意见，按持久化设置走"，
    与显式 ``False`` 是两种语义。早期实现把 ``None`` 强行转成 ``bool``，
    会把用户设置页里打开的题图/尾图静默关掉——所以这里必须保留 None。
    """
    val = kwargs.get(key)
    if val is None:
        return None
    return bool(val)


def collect_epub_options(kwargs: Dict[str, Any], store: DataStore) -> Dict[str, Any]:
    """把散落的 EPUB 排版选项收敛成一个 dict，供 build_txt 直接透传。

    四个插件（七猫/文库8/GUI规则/阅读书源）原先各抄一份 18~30 行的
    ``opt(...)`` 取值代码，任何一个选项加进来都要改四处。

    **布尔项的 None 语义必须保留**：``build_txt`` 用 ``None`` 表示
    "未指定，按持久化设置走"。把 None 归一成 False 会让用户设置页里
    打开的题图/尾图在没有 kwargs 的调用路径上被静默关掉——这是本函数
    早期版本的真实缺陷，勿再"顺手"改成 bool。
    """
    return {
        "chapter_font": str(_opt(kwargs, store, "chapter_font", "builtin:mashan")
                            or "builtin:mashan"),
        "volume_font": str(_opt(kwargs, store, "volume_font", "builtin:zhimang")
                           or "builtin:zhimang"),
        "chapter_color": str(_opt(kwargs, store, "chapter_color", "") or ""),
        "volume_color": str(_opt(kwargs, store, "volume_color", "") or ""),
        # 以下四项刻意返回 Optional[bool]，None=未指定
        "colorize_dialogue": _bool_opt(kwargs, store, "colorize_dialogue", True),
        "chapter_hero": _bool_opt(kwargs, store, "chapter_hero", False),
        "hero_mode": str(_opt(kwargs, store, "hero_mode", "rotate") or "rotate"),
        "hero_fixed": str(_opt(kwargs, store, "hero_fixed", "") or ""),
        "chapter_tail": _bool_opt(kwargs, store, "chapter_tail", False),
        "tail_mode": str(_opt(kwargs, store, "tail_mode", "rotate") or "rotate"),
        "tail_fixed": str(_opt(kwargs, store, "tail_fixed", "") or ""),
        "smart_art": _bool_opt(kwargs, store, "smart_art", True),
    }


def _discard_products(written: List[Dict[str, Any]], volume_root: str,
                      created_root: bool) -> None:
    """失败清理：删已写出的半成品；文件夹按「是否本次新建」分级处理。"""
    for item in written:
        path = item.get("file_path", "")
        if not path:
            continue
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    try:
        if created_root:
            shutil.rmtree(volume_root, ignore_errors=True)
        elif os.path.isdir(volume_root) and not os.listdir(volume_root):
            os.rmdir(volume_root)
    except OSError:
        pass


def _render_volumes(
    *,
    spec: "VolumeExportSpec",
    source: Any,
    book_id: Any,
    volume_root: str,
    created_root: bool,
    fmt: str,
    title: str,
    kwargs: Dict[str, Any],
    chosen: Sequence[Dict[str, Any]],
    texts: Sequence[str],
    epub_opts: Dict[str, Any],
    base_tpl: str,
    progress_cb: Optional[Callable[..., None]],
    download_cancelled_cls: type,
    volume_filename_template: Callable[..., str],
    volume_label: Callable[[Dict[str, Any]], str],
) -> tuple:
    """逐卷渲染：返回 (written, failed, vol_state)。失败卷记进 failed 标红。"""
    n = len(chosen)
    span = 59.0 / n  # 40 → 99
    written: List[Dict[str, Any]] = []
    failed: List[str] = []
    # 每卷实时进度明细（供任务队列的可收缩卡片逐卷显示），与具体书名/卷名无关
    vol_state: List[Dict[str, Any]] = [{
        "name": str(v.get("name") or f"第{i + 1}卷"),
        "chapters": int(v.get("count", 0) or 0),
        "progress": 0,
        "status": "waiting",
    } for i, v in enumerate(chosen)]

    def _report(percent: int) -> None:
        """上报总进度 + 每卷明细；兼容只接受单参数的旧 progress_cb。"""
        if progress_cb is None:
            return
        try:
            progress_cb(percent, volumes=vol_state)
        except TypeError:  # 旧回调签名 progress_cb(p)
            progress_cb(percent)

    for i, vol in enumerate(chosen):

        def _vol_progress(_p: Any, _base: float = 40 + i * span,
                          _span: float = span, _i: int = i) -> None:
            pct = max(0, min(100, int(_p)))
            vol_state[_i]["progress"] = pct
            vol_state[_i]["status"] = "downloading" if pct < 100 else "done"
            _report(min(99, int(_base + (pct / 100.0) * _span)))

        vol_state[i]["status"] = "downloading"
        vol_state[i]["progress"] = 0
        _report(min(99, int(40 + i * span)))

        try:
            cover = None
            if spec.volume_cover and source is not None:
                cover = spec.volume_cover(source, vol, texts, str(book_id))
            build_kwargs: Dict[str, Any] = {
                "book_id": str(book_id),
                "save_path": volume_root,
                "fmt": fmt,
                "progress_cb": _vol_progress,
                "title_hint": title,
                "author_hint": str(kwargs.get("author") or ""),
                "start_chapter": int(vol["start"]),
                "end_chapter": int(vol["end"]),
                "filename_template": volume_filename_template(base_tpl, vol["name"]),
                "colorize_dialogue": epub_opts["colorize_dialogue"],
                "chapter_font": epub_opts["chapter_font"],
                "volume_font": epub_opts["volume_font"],
                "chapter_color": epub_opts["chapter_color"],
                "volume_color": epub_opts["volume_color"],
                "chapter_hero": epub_opts["chapter_hero"],
                "hero_mode": epub_opts["hero_mode"],
                "hero_fixed": epub_opts["hero_fixed"],
                "chapter_tail": epub_opts["chapter_tail"],
                "tail_mode": epub_opts["tail_mode"],
                "tail_fixed": epub_opts["tail_fixed"],
                "smart_art": epub_opts["smart_art"],
                "source": source,
            }
            if cover:
                if spec.cover_kwarg == "cover_bytes":
                    # 哔哩走 cover_bytes（整本封面槽位，避免与 cover_override
                    # 的「AI 超分封面」语义混淆）；文库8 走 cover_override。
                    build_kwargs["cover_bytes"] = cover
                else:
                    build_kwargs["cover_override"] = cover
            result = _build_txt_callable()(**build_kwargs)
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
        except download_cancelled_cls:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{volume_label(vol)}: {exc}")
            vol_state[i]["status"] = "failed"
            vol_state[i]["error"] = str(exc)
            _report(min(99, int(40 + (i + 1) * span)))
    return written, failed, vol_state


def _check_missing_images(spec, source, chosen, texts) -> List[str]:
    """严格模式：只校验「所选卷」范围内的插图，返回缺失 URL 列表。"""
    if not (spec.strict_images and spec.missing_images and source is not None):
        return []
    scope_texts: List[str] = []
    for vol in chosen:
        for ch in vol.get("chapters", []):
            idx = int(ch.get("index", 0) or 0)
            if 0 <= idx < len(texts):
                scope_texts.append(texts[idx])
    return spec.missing_images(source, scope_texts) or []


def _prepare_volume_root(save_path: str, name: str, title: str,
                         detail: Dict[str, Any], fallback: str,
                         sanitize_filename: Callable[[str], str]):
    """建「书名/」子目录，返回 (volume_root, folder_name, created_root, error)。"""
    folder_name = sanitize_filename(
        title or str(detail.get("title") or "") or fallback
    ) or fallback
    volume_root = os.path.join(save_path, folder_name)
    created_root = not os.path.isdir(volume_root)
    try:
        os.makedirs(volume_root, exist_ok=True)
    except OSError as exc:
        return volume_root, folder_name, created_root, exc
    return volume_root, folder_name, created_root, None


def export_volumes(
    spec: VolumeExportSpec,
    *,
    book_id: Any,
    save_path: str,
    fmt: str,
    progress_cb: Optional[Callable[..., None]],
    kwargs: Dict[str, Any],
    mode: str,
    selected_volumes: Optional[Sequence[str]],
    download_result_cls: Callable[..., Any],
    download_cancelled_cls: type,
    sanitize_filename: Callable[[str], str],
    volumes_api: Any,
) -> Any:
    """按卷导出一本书：全书正文只抓一次，按卷切片写出多个文件。

    :param download_result_cls: 插件的 ``DownloadResult``（避免循环导入）
    :param download_cancelled_cls: 插件的 ``DownloadCancelled``
    :param sanitize_filename: ``gui.qimao_core.sanitize_filename``
    :param volumes_api: ``gui.wenku8_core.wenku8_volumes`` 模块（group_volumes 等）
    """
    name = spec.source_name
    title = str(kwargs.get("title") or "")
    fallback = f"book_{book_id}"

    def _result(**kw: Any) -> Any:
        kw.setdefault("book_id", str(book_id))
        kw.setdefault("title", title or fallback)
        return download_result_cls(**kw)

    def _fail(message: str, extra: Optional[Dict[str, Any]] = None) -> Any:
        _close()
        return _result(success=False, message=message, extra=extra or {})

    epub_opts = collect_epub_options(kwargs, DataStore())
    base_tpl = str(kwargs.get("filename_template") or "")

    source = spec.make_source() if spec.make_source else None
    session = spec.session_of(source) if (spec.session_of and source is not None) else None
    if spec.prepare and source is not None:
        spec.prepare(source, book_id, session)

    def _close() -> None:
        if spec.close_source and source is not None:
            spec.close_source(source)

    def _prefetch_progress(done: int, total: int) -> None:
        if progress_cb is not None and total:
            progress_cb(min(40, 2 + int(done / total * 38)))

    try:
        detail, catalog, texts = source.prefetch_book(
            book_id, session, on_progress=_prefetch_progress)
    except download_cancelled_cls:
        _close()
        raise
    except Exception as exc:  # noqa: BLE001
        return _fail(spec.msg_prefetch_fail.format(name=name, exc=exc))

    chosen = volumes_api.select_volumes(
        volumes_api.group_volumes(catalog), mode, selected_volumes)
    if not chosen:
        return _fail(spec.msg_no_volume.format(name=name))

    missing_imgs = _check_missing_images(spec, source, chosen, texts)
    if missing_imgs:
        return _fail(
            f"{spec.fail_prefix}下载失败：本次要导出的卷里有 {len(missing_imgs)} 张"
            "插图未能下载，" + (spec.strict_note or "图和书必须一起下载成功，本次不出书。")
            + f"示例：{missing_imgs[0][:120]}",
            {"images_failed": len(missing_imgs)},
        )

    # 分卷产物统一收进「书名/」子目录，而不是平铺在保存目录根部。
    folder_name = sanitize_filename(
        title or str(detail.get("title") or "") or fallback
    ) or fallback
    volume_root = os.path.join(save_path, folder_name)
    created_root = not os.path.isdir(volume_root)
    try:
        os.makedirs(volume_root, exist_ok=True)
    except OSError as exc:
        return _fail(spec.msg_mkdir_fail.format(
            name=name, folder=folder_name, exc=exc))

    try:
        written, failed, vol_state = _render_volumes(
            spec=spec, source=source, book_id=book_id,
            volume_root=volume_root, created_root=created_root,
            fmt=fmt, title=title, kwargs=kwargs, chosen=chosen, texts=texts,
            epub_opts=epub_opts, base_tpl=base_tpl, progress_cb=progress_cb,
            download_cancelled_cls=download_cancelled_cls,
            volume_filename_template=volumes_api.volume_filename_template,
            volume_label=volumes_api.volume_label,
        )
    finally:
        _close()

    # 任一卷失败即整单失败：清理半成品，避免残缺文件误导用户。
    if failed:
        _discard_products(written, volume_root, created_root)
        return _result(
            success=False,
            message=(f"{spec.fail_prefix}下载失败：{spec.volume_fail_note}"
                     f"共 {len(failed)} 卷未成功（"
                     + "；".join(failed[:3]) + "）"),
            extra={"volume_failures": failed,
                   "volumes_written_discarded": len(written),
                   "volumes_progress": vol_state},
        )
    if not written:
        return _result(success=False,
                       message=spec.msg_nothing_written.format(name=name))
    if progress_cb is not None:
        progress_cb(100)

    total_chapters = sum(int(v.get("count", 0)) for v in written)
    fmt_label = {"txt": "TXT", "chapter": "分章TXT", "epub": "EPUB"}.get(fmt, fmt)
    msg = (f"已按卷导出 {len(written)} 卷，共 {total_chapters} 章"
           f"（{fmt_label}·{name}{spec.success_note}）→ 文件夹：{folder_name}")
    return download_result_cls(
        book_id=str(book_id),
        title=title or str(detail.get("title") or fallback),
        success=True,
        file_path=written[0].get("file_path", ""),
        message=msg,
        extra={
            "chapters": total_chapters,
            "total": len(catalog),
            "format": fmt,
            "real": True,
            "source": spec.source_key,
            "volume_mode": mode,
            "output_dir": volume_root,
            "volumes": written,
            "volumes_progress": vol_state,  # 每卷最终状态，供队列卡片逐卷显示
            "volume_failures": [],
            "images_failed": 0,
            "author": str(detail.get("author") or kwargs.get("author") or ""),
        },
    )
