# -*- coding: utf-8 -*-
"""封面高清化工具（下载页「封面高清化」分组的后端）。

两条能力，均为**可选、失败降级、零侵入**：

1. 以图搜图找原图（reverse search）
   - 在线识图引擎（SauceNAO/ASCII2D/Yandex/百度）近年普遍加了反爬或付费墙，
     匿名 API 大多 403、解析随页面改版失效，无法保证稳定自动出图。
   - 因此本模块采用「打开浏览器引擎页 → 用户上传小封面 → 复制找到的高清图
     地址或另存为本地图 → 粘贴/选择回来」的可靠路径；同时保留可选的程序化
     引擎（SauceNAO API Key 由用户在设置里填），填了就自动搜，没填就走浏览器。
   - 绝不因为识图失败而阻断下载。

2. AI 超分放大（Real-ESRGAN ncnn-vulkan）
   - 把 217x310 的压缩小图放大 4 倍并去压缩伪影，用于封面/插图观感增强。
   - 可选 2K/4K 长边输出：4x AI 不够时再跑一次 4x，缩放到 2048/3840 长边。
   - **不打包进软件**：首次使用时按需下载官方 Windows 绿色包（约 43MB，含
     exe+模型）到 ~/.qimao_gui/cover_hd/，之后复用。避免软件本体体积暴增。
   - 需要 Vulkan 支持（核显/N卡/AMD 均可）；无 Vulkan 或下载失败时降级，
     保留原图，绝不抛异常到 UI 线程。

设计契约：所有公共入口失败返回空串/b""，不抛异常；缓存命中零网络。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import zipfile
from typing import Callable, Optional, Tuple

from .logutil import log_error

# ---------------------------------------------------------------- 常量

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".qimao_gui", "cover_hd")
EXE_NAME = "realesrgan-ncnn-vulkan.exe"
MODEL_DEFAULT = "realesrgan-x4plus-anime"  # 动漫插画专用，封面效果最佳

# Real-ESRGAN ncnn-vulkan 的 -s 只支持 2/3/4，且上游 2x/3x 有裁切风险，
# 因此 AI 推理固定跑满 4x；更大的 2K/4K 输出通过「二次 4x + 目标缩放」实现。
AI_SCALE = 4
TARGET_4X = 0
TARGET_2K = 2048
TARGET_4K = 3840
TARGET_CHOICES: Tuple[Tuple[int, str], ...] = (
    (TARGET_4X, "4× 原比例（最快，细节最稳）"),
    (TARGET_2K, "2K 长边 2048（深度增强）"),
    (TARGET_4K, "4K 长边 3840（深度增强，较慢）"),
)
SETTINGS_KEY = "cover_hd_target_long_edge"

# 官方完整包（exe + 全部模型），解压即用；仅 Windows 桌面版使用
_UPLOADER_URL = (
    "https://github.com/xinntao/Real-ESRGAN/releases/download/"
    "v0.2.5.0/realesrgan-ncnn-vulkan-20220424-windows.zip"
)
# 下载镜像（国内可达优先）
_MIRRORS = (
    _UPLOADER_URL,
    "https://ghfast.top/" + _UPLOADER_URL,
    "https://gh-proxy.com/" + _UPLOADER_URL,
)

# 以图搜图引擎：打开浏览器页让用户上传（本地文件搜不了，必须走网页上传）
REVERSE_ENGINES = {
    "saucenao": ("SauceNAO（动漫图库最全）", "https://saucenao.com/"),
    "ascii2d": ("ASCII2D（二次元/同人）", "https://ascii2d.net/"),
    "yandex": ("Yandex（通用识图）", "https://yandex.com/images/"),
    "baidu": ("百度识图（国内快）", "https://graph.baidu.com/"),
}


# ---------------------------------------------------------------- 路径


def tool_dir() -> str:
    """超分工具与模型的本地目录。"""
    return CACHE_DIR


def exe_path() -> str:
    return os.path.join(CACHE_DIR, EXE_NAME)


def is_ready() -> bool:
    """超分工具是否已就绪（exe 存在）。"""
    return os.path.isfile(exe_path())


def output_path_for(src_path: str) -> str:
    """给定源图，返回超分输出路径（同目录，后缀 _hd.png）。"""
    base, _ = os.path.splitext(src_path)
    return base + "_hd.png"


def image_size(path: str) -> Tuple[int, int]:
    """读取本地图片尺寸；失败返回 (0, 0)，绝不抛异常。"""
    if not path or not os.path.isfile(path):
        return 0, 0
    try:
        from PIL import Image
        with Image.open(path) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:  # noqa: BLE001
        return 0, 0


def normalize_target(value) -> int:
    """把用户选择的输出档位归一到 0 / 2048 / 3840。"""
    try:
        v = int(value or 0)
    except (TypeError, ValueError):
        return TARGET_4X
    return v if v in (TARGET_2K, TARGET_4K) else TARGET_4X


def configured_target() -> int:
    """读取持久化的超分输出档位；读失败退回 4×。"""
    try:
        from .datastore import DataStore
        return normalize_target(DataStore().settings_get(SETTINGS_KEY, TARGET_4X))
    except Exception:  # noqa: BLE001
        return TARGET_4X


def set_configured_target(value) -> int:
    """持久化超分输出档位，返回归一化后的值。"""
    target = normalize_target(value)
    try:
        from .datastore import DataStore
        DataStore().settings_set(SETTINGS_KEY, target)
    except Exception:  # noqa: BLE001
        pass
    return target


def _resize_to_target(path: str, target_long_edge: int,
                      sharpen: bool = False) -> str:
    """把 AI 结果按长边缩放到 2K/4K。

    默认（普通清晰化）：只用 Lanczos，不做锐化。阅读器书架把封面大幅降采样
    成小缩略图时，高频伪影会混叠成灰雾，所以默认输出必须平滑。

    ``sharpen=True`` 仅供「强制 AI 清晰化」使用，恢复第一版算法里的
    UnsharpMask 轻度锐化；这是用户主动要求“更锐利”的显式通道。
    """
    target = normalize_target(target_long_edge)
    if not target or not path or not os.path.isfile(path):
        return path
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
            long_edge = max(w, h)
            if long_edge <= 0:
                return path
            # 4x AI 结果（长边约 1200）放大到 2K/4K；只有完全相等才跳过，
            # 避免无意义的重编码。
            if long_edge == target:
                return path
            scale = target / float(long_edge)
            size = (max(1, int(round(w * scale))),
                    max(1, int(round(h * scale))))
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
            out = im.convert("RGB").resize(size, resample)
            if sharpen:
                from PIL import ImageFilter
                out = out.filter(ImageFilter.UnsharpMask(
                    radius=1.2, percent=90, threshold=3))
            out.save(path, format="PNG")
            return path
    except Exception:  # noqa: BLE001
        return path


def is_hd_image(path: str) -> bool:
    """是否已是高清封面（≥300×420），是则无需再超分。"""
    w, h = image_size(path)
    return w >= 300 and h >= 420


def is_image_data(data: bytes) -> bool:
    """校验字节是否为常见图片格式（jpg/png/gif/webp）。"""
    head = (data or b"")[:16]
    return (
        head.startswith(b"\xff\xd8")
        or head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith(b"GIF8")
        or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
    )


def book_cover_bytes(book: dict) -> bytes:
    """取本书当前封面原图（文库8），供「一键清晰化当前封面」兜底使用。

    优先级：
    1. 本地 Bangumi 官方大图缓存（零网络，弹窗头图加载线程已尝试落盘）；
    2. 文库8站点封面直链 / App 二进制接口（通常 217×310 小图）；
    3. book 携带的 cover URL（其它来源兜底）。

    这里**不再联网搜索 Bangumi**：下载弹窗打开时头图线程已经做过一次，
    失败就说明严格匹配没命中；在用户点击清晰化时重试只会白等几十秒。
    """
    try:
        from .wenku8_core.wenku8_official_cover import (
            cached_official_cover, extract_aid,
        )
        from .wenku8_core import wenku8_app_api as _app
        book = book or {}
        raw = str(book.get("cover_aid") or book.get("id")
                  or book.get("cover") or "")
        aid = extract_aid(raw)
        hit = cached_official_cover(aid) if aid else b""
        if is_image_data(hit):
            return hit
        if aid.isdigit():
            hit = _app.fetch_cover_data(aid)
            if is_image_data(hit):
                return hit
        url = str(book.get("cover") or "")
        if url.startswith(("http://", "https://")):
            from .cover_helper import fetch_cover_smart
            hit = fetch_cover_smart(url, str(book.get("title") or ""))
            if is_image_data(hit):
                return hit
    except Exception:  # noqa: BLE001
        pass
    return b""


# ---------------------------------------------------------------- 以图搜图


def open_reverse_engine(engine: str = "saucenao") -> bool:
    """在系统浏览器打开以图搜图引擎页，用户上传小封面即可找原图。

    返回是否成功调用浏览器。失败返回 False，不抛异常。
    """
    url = (REVERSE_ENGINES.get(engine) or REVERSE_ENGINES["saucenao"])[1]
    try:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        return bool(QDesktopServices.openUrl(QUrl(url)))
    except Exception:  # noqa: BLE001
        try:
            import webbrowser
            return bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001
            return False


def search_with_api(image_path: str, api_key: str,
                    timeout: int = 25) -> list:
    """可选：用 SauceNAO API Key 自动以图搜图。

    用户在设置里填了 key 才走这里；返回候选 [{url, similarity, title}]，
    失败返回空列表。需 PicImageSearch（可选依赖），缺失时静默降级。
    """
    if not api_key or not image_path or not os.path.isfile(image_path):
        return []
    try:
        import asyncio
        from PicImageSearch import Network, SauceNAO  # type: ignore

        async def _run() -> list:
            async with Network(timeout=timeout) as client:
                sauce = SauceNAO(client=client, api_key=api_key)
                with open(image_path, "rb") as f:
                    resp = await sauce.search(f)
            out = []
            for it in (getattr(resp, "raw", None) or [])[:10]:
                url = str(getattr(it, "url", "") or "")
                if not url.startswith("http"):
                    continue
                out.append({
                    "url": url,
                    "similarity": float(getattr(it, "similarity", 0) or 0),
                    "title": str(getattr(it, "title", "") or ""),
                })
            return out

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            # 在已有事件循环（GUI）里不能 asyncio.run，另起线程跑
            box: dict = {}

            def _worker() -> None:
                try:
                    box["r"] = asyncio.run(_run())
                except Exception:  # noqa: BLE001
                    box["r"] = []

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            t.join(timeout + 5)
            return box.get("r", [])
        return asyncio.run(_run())
    except Exception:  # noqa: BLE001
        return []


def download_image(url: str, timeout: int = 20) -> bytes:
    """下载图片 URL 的字节（用于「粘贴高清图地址」）。失败返回 b""。"""
    url = str(url or "").strip()
    if not url.startswith(("http://", "https://")):
        return b""
    try:
        import requests
        resp = requests.get(url, timeout=timeout, headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
            ),
            "Referer": "https://bgm.tv/",
        })
        raw = resp.content or b""
        # 简单图片校验
        if raw[:2] == b"\xff\xd8" or raw[:8] == b"\x89PNG\r\n\x1a\n" \
                or raw[:4] == b"RIFF":
            return raw
        return b""
    except Exception:  # noqa: BLE001
        return b""


def save_bytes_as_cover(data: bytes, src_hint: str = "") -> str:
    """把图片字节保存为本地封面临时文件，返回路径；失败返回空串。

    供下载页「粘贴高清图 URL / 选本地图」后落盘，再由 options() 透传给内核。
    """
    if not data:
        return ""
    try:
        from PIL import Image
        import io
        ext = ".png"
        try:
            with Image.open(io.BytesIO(data)) as im:
                ext = "." + (im.format or "PNG").lower()
                if ext == ".jpg":
                    ext = ".jpg"
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(CACHE_DIR, exist_ok=True)
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", os.path.basename(src_hint))[:24] or "cover"
        path = os.path.join(CACHE_DIR, f"hd_{safe}{ext}")
        with open(path, "wb") as f:
            f.write(data)
        return path
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- AI 超分


def _download_tool(progress_cb: Optional[Callable[[int], None]] = None) -> bool:
    """按需下载超分绿色包到用户目录。返回是否成功。"""
    try:
        import requests
        os.makedirs(CACHE_DIR, exist_ok=True)
        zip_path = os.path.join(CACHE_DIR, "realesrgan.zip")
        last_exc: Optional[Exception] = None
        for url in _MIRRORS:
            try:
                with requests.get(url, stream=True, timeout=60, headers={
                    "User-Agent": "Mozilla/5.0",
                }) as resp:
                    if resp.status_code != 200:
                        raise RuntimeError(f"HTTP {resp.status_code}")
                    total = int(resp.headers.get("content-length") or 0)
                    got = 0
                    with open(zip_path, "wb") as f:
                        for chunk in resp.iter_content(1024 * 256):
                            if chunk:
                                f.write(chunk)
                                got += len(chunk)
                                if total and progress_cb:
                                    progress_cb(min(95, int(got * 95 / total)))
                if os.path.getsize(zip_path) < 1024 * 1024:
                    raise RuntimeError("下载文件过小")
                with zipfile.ZipFile(zip_path) as zf:
                    zf.extractall(CACHE_DIR)
                # 部分包把 exe 放在子目录，规整到根
                found = _find_exe(CACHE_DIR)
                if found and found != exe_path():
                    shutil.move(found, exe_path())
                try:
                    os.remove(zip_path)
                except Exception:  # noqa: BLE001
                    pass
                if progress_cb:
                    progress_cb(100)
                return is_ready()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                continue
        # 全部镜像失败：静默返回 False 会让用户无从排查，记录最后一次异常
        log_error("封面超分工具下载失败（全部镜像）", last_exc, tag="cover_hd")
        return False
    except Exception:  # noqa: BLE001
        return False


def _find_exe(root: str) -> str:
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if name.lower() == EXE_NAME.lower():
                return os.path.join(dirpath, name)
    return ""


def ensure_tool(progress_cb: Optional[Callable[[int], None]] = None) -> bool:
    """确保超分工具就绪；未就绪则按需下载。返回是否可用。"""
    if is_ready():
        return True
    return _download_tool(progress_cb)


def _run_esrgan(src_path: str, out_path: str, model: str,
                tta: bool = True) -> bool:
    """跑一次 Real-ESRGAN 4x 推理；失败返回 False。"""
    cmd = [
        exe_path(),
        "-i", src_path,
        "-o", out_path,
        "-n", model,
        "-s", str(AI_SCALE),
        "-f", "png",
    ]
    if tta:
        cmd.append("-x")  # TTA 多尺度增强，封面细节更稳，速度略慢
    try:
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
            startupinfo.wShowWindow = 0
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=360,
            startupinfo=startupinfo,
            cwd=CACHE_DIR,
        )
        if proc.returncode != 0:
            # 老版本绿色包可能没有 -x；退回无 TTA 再试一次。
            if tta:
                return _run_esrgan(src_path, out_path, model, tta=False)
            return False
        return os.path.isfile(out_path) and os.path.getsize(out_path) > 1024
    except Exception:  # noqa: BLE001
        return False


def upscale(src_path: str, out_path: str = "", scale: int = AI_SCALE,
            model: str = MODEL_DEFAULT,
            target_long_edge: Optional[int] = None,
            progress_cb: Optional[Callable[[int], None]] = None,
            legacy_force: bool = False) -> str:
    """用 Real-ESRGAN 把图片超分放大。返回输出路径；失败返回空串。

    - src_path: 源图（本地文件）
    - out_path: 输出路径，缺省为源图同目录 _hd.png
    - scale: 兼容旧参数；ncnn-vulkan 的 2x/3x 有裁切风险，固定用 4x 推理
    - target_long_edge: 0=仅 4x；2048=2K；3840=4K（按长边）。None=读持久化设置
    - progress_cb: 进度回调
    - legacy_force: 仅供「强制 AI 清晰化」使用。True 时恢复第一版算法：
      4x AI 不够目标尺寸时再跑一次 4x AI，最后 Lanczos + UnsharpMask 锐化。
      普通清晰化保持当前单次 AI + Lanczos（不锐化）的平滑流程。
    - 失败（无 exe / 无 Vulkan / 进程异常）一律返回空串，不抛异常。
    """
    if not src_path or not os.path.isfile(src_path):
        return ""
    if not ensure_tool(progress_cb):
        return ""
    target = normalize_target(
        configured_target() if target_long_edge is None else target_long_edge)
    out_path = out_path or output_path_for(src_path)
    base, ext = os.path.splitext(out_path)
    ext = ext or ".png"
    tmp1 = base + "_esrgan1.png"
    tmp2 = base + "_esrgan2.png"
    try:
        if not _run_esrgan(src_path, tmp1, model, tta=True):
            return ""
        final = tmp1
        # 普通清晰化：单次 4x AI + Lanczos，不做二次 AI、不锐化。
        # 强制 AI 清晰化：恢复第一版——4x 不够目标尺寸时再跑一次 4x AI，
        # 再由 _resize_to_target(sharpen=True) 做 Lanczos + UnsharpMask。
        if legacy_force and target:
            w, h = image_size(tmp1)
            if max(w, h) and max(w, h) < target:
                if _run_esrgan(tmp1, tmp2, model, tta=True):
                    final = tmp2
        if target:
            final = _resize_to_target(
                final, target, sharpen=bool(legacy_force))
        if final != out_path:
            shutil.copyfile(final, out_path)
        if progress_cb:
            progress_cb(100)
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
            return out_path
        return ""
    except Exception:  # noqa: BLE001
        return ""
    finally:
        for tmp in (tmp1, tmp2):
            try:
                if tmp != out_path and os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:  # noqa: BLE001
                pass


def supported() -> bool:
    """当前平台是否支持（仅 Windows ncnn-vulkan 绿色包）。"""
    return os.name == "nt"
