"""
增量追更核心：对比本地已下载章节数与线上目录，只取新增章节。

策略：
- TXT：真正增量——下载缓存 ZIP 后，仅解密新章，追加写入原 .txt 文件。
- EPUB / 分章：EPUB 重建代价高且需保持排版一致，采用"重新生成整本"（缓存 ZIP
  已含全书，速度很快），保证排版/字体/颜色与首次下载完全一致。

对外主入口：check_updates(follows, ...) -> [{...}] 与 perform_follow(rec, ...)
"""

from __future__ import annotations

import os
import zipfile
from typing import Any, Callable, Dict, List, Optional

import requests

from . import qimao_core as core
from .logutil import logger


def estimate_local_chapters(file_path: str, fmt: str = "txt") -> int:
    """估算本地文件已有章数，作为首次追更的基准。"""
    import re
    if not file_path or not os.path.isfile(file_path):
        return 0
    try:
        if fmt == "epub":
            with zipfile.ZipFile(file_path) as z:
                # 章节 xhtml 文件数（排除 nav/toc）
                return sum(1 for n in z.namelist()
                           if re.search(r"ch_\d+\.xhtml$", n)
                           or re.search(r"chapter\d+\.xhtml$", n, re.I))
        # TXT：统计匹配章节标题的行
        ch_re = re.compile(
            r"^\s*(第[零一二三四五六七八九十百千万两〇0-9]+\s*[章节回部篇卷]"
            r"|第[零一二三四五六七八九十百千万两〇0-9]{2,}"
            r"|[Cc]hapter\s*\d+|序章|楔子|番外|尾声|后记)")
        count = 0
        # utf-8-sig 向下兼容无 BOM 文件，同时避免下载产物的 BOM 变成替换符
        with open(file_path, encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                if ch_re.match(line):
                    count += 1
        return count
    except Exception as exc:  # noqa: BLE001
        logger.error(f"估算本地章数失败 {file_path}", exc=exc, tag="follow")
        return 0


def check_one(rec: Dict[str, Any], session=None) -> Dict[str, Any]:
    """检查单本追更记录是否有新章。返回带 new_chapters 的字典。"""
    session = session or requests.Session()
    bid = str(rec.get("book_id", ""))
    source = core.book_source_for(rec.get("source", ""))
    out = dict(rec)
    out["has_new"] = False
    out["new_chapters"] = 0
    out["error"] = ""
    try:
        catalog = source.fetch_catalog(bid, session)
        remote_total = len(catalog)
        local_total = int(rec.get("last_chapter", 0) or 0)
        out["remote_total"] = remote_total
        out["local_total"] = local_total
        if remote_total > local_total:
            out["has_new"] = True
            out["new_chapters"] = remote_total - local_total
            try:
                detail = source.fetch_detail(bid, session) or {}
                out["title"] = detail.get("title") or rec.get("title", "")
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        logger.error(f"追更检查失败 {bid}", exc=exc, tag="follow")
    return out


def check_updates(follows: List[Dict[str, Any]],
                  progress_cb: Optional[Callable[[int, int], None]] = None) -> List[Dict[str, Any]]:
    """批量检查追更。"""
    session = requests.Session()
    results: List[Dict[str, Any]] = []
    for i, rec in enumerate(follows, 1):
        results.append(check_one(rec, session))
        if progress_cb:
            progress_cb(i, len(follows))
    return results


def follow_txt(rec: Dict[str, Any], path: str,
               progress_cb: Optional[Callable[[int], None]] = None) -> Dict[str, Any]:
    """TXT 真增量：只下新章并追加到已有 txt。"""
    bid = str(rec.get("book_id", ""))
    source = core.book_source_for(rec.get("source", ""))
    local_total = int(rec.get("last_chapter", 0) or 0)
    session = requests.Session()
    catalog = source.fetch_catalog(bid, session)
    remote_total = len(catalog)
    if remote_total <= local_total:
        return {"changed": False, "total": remote_total, "message": "暂无新章节"}
    new_catalog = catalog[local_total:]  # 索引从 local_total 起的都是新章（前 local_total 章已下）

    appended = 0
    # 部分场景（如追更）没有进度回调，统一给空实现，避免内核内 report(None) 崩溃
    cb = progress_cb or (lambda _p: None)
    # 层级追更：三源目录已归一带卷/集元数据时，新章跨卷/跨集也要写标题行，
    # 保持与首次下载一致、微信读书导入后目录层级不丢。前一章取已下载的最后一章。
    try:
        from .hierarchy import has_hierarchy, txt_heading_lines
        tiered = has_hierarchy(catalog)
    except Exception:  # noqa: BLE001
        tiered = False
        txt_heading_lines = None
    prev = catalog[local_total - 1] if local_total > 0 else None
    # 关键：必须以「连续成功的前缀」推进 last_chapter，不能因为后面章节成功就
    # 把中间失败的章一起算成已下载——否则那一章永久丢失、下次追更也补不回来。
    # 因此遇到第一处失败/空正文就停止追加（不跳过继续写后面的章），
    # 保证本地文件始终是「前 N 章完整、无跳号」，下次从断点继续即可补齐。
    first_error = ""
    # 七猫：缓存 ZIP + AES 解密；番茄：官网正文 + 字体解密；追加逻辑完全共用
    with source.context(bid, session, cb) as ctx, open(path, "a", encoding="utf-8") as f:
            for ch in new_catalog:
                try:
                    text = source.chapter_text(ctx, ch, session, cb)
                except Exception as exc:  # noqa: BLE001
                    logger.error(f"追更取章失败 {ch['id']}", exc=exc, tag="follow")
                    first_error = first_error or f"{ch.get('title') or ch['id']}: {exc}"
                    break
                if not text:
                    first_error = first_error or f"{ch.get('title') or ch['id']}: 正文为空"
                    break
                heads = ""
                if tiered and txt_heading_lines is not None:
                    heads = txt_heading_lines([ch], 0, prev)
                f.write(f"{heads}\n\n{ch['title']}\n\n{text}\n")
                prev = ch
                appended += 1
    if progress_cb:
        progress_cb(100)
    # new_total = 本地已连续到第几章（供 last_chapter 使用）；total 仍是线上总数。
    new_total = local_total + appended
    if first_error:
        msg = f"已追加 {appended} 章，第 {new_total + 1} 章起抓取失败，下次追更会重试（{first_error}）"
    else:
        msg = f"已追加 {appended} 章"
    return {"changed": appended > 0, "appended": appended,
            "total": remote_total, "new_total": new_total,
            "message": msg}
