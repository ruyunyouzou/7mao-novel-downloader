"""下载选项对话框：选择章节范围、格式，并预览输出文件名。

EPUB 排版选项只影响本次下载（临时覆盖全局设置），不修改设置页的持久化值。
"""

from __future__ import annotations

import os
from typing import Any, Dict

from PySide6.QtGui import QColor, QPixmap, QImage
from PySide6.QtCore import Qt, QThread, Signal, QStandardPaths
from PySide6.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QSpinBox, QCheckBox, QLineEdit, QColorDialog, QGroupBox,
    QScrollArea, QFrame, QFileDialog, QMessageBox, QRadioButton,
    QButtonGroup, QTreeWidget, QTreeWidgetItem,
)

from .qimao_core import (render_filename, font_combo_items,
                         CHAPTER_TITLE_COLOR, VOLUME_TITLE_COLOR,
                         TITLE_COLOR_PRESETS, sanitize_filename)
from .nation_theme import color_swatch_icon
from .i18n import tr
from . import orphan_threads as _orphan_threads


# 目录加载线程可能仍在跑网络请求时对话框就被关闭。无 parent 的 QThread
# 一旦失去引用被 GC/PySide6 销毁，会直接 abort 整个进程（"QThread: Destroyed
# while thread is still running"），且第二次关闭对话框才触发——正是用户反馈的
# 「第一次关不退出、第二次关就退出」根因。
#
# 历史上这里有三个各自独立的模块级 set（catalog / cover_hd / hero），
# 但主窗口 closeEvent 只记得收尾 book_card 与 AsyncCover 那两套——
# 于是「打开过下载弹窗再退出程序」必然 abort。现在统一登记到
# gui.orphan_threads，退出时一处收尾全部。
#
# 下面三个别名指向同一张登记表，只为兼容既有测试/诊断脚本对这些名字的引用，
# 新代码请直接用 _orphan_threads.register / unregister。
_orphan_catalog_workers = _orphan_threads.registry_set()
_orphan_cover_hd_workers = _orphan_threads.registry_set()
_orphan_hero_loaders = _orphan_threads.registry_set()


def _release_hero_loader(loader: QThread) -> None:
    _orphan_threads.unregister(loader)
    try:
        loader.deleteLater()
    except RuntimeError:  # noqa: BLE001
        pass


class _HeroCoverLoader(QThread):
    """头图卡封面异步加载（与搜索结果书卡同一套通道，失败静默回退首字）。

    通道优先级与 BookCard.CoverLoader 一致：
    1. 文库8 App API 专用二进制接口 / Bangumi 官方大图（按 aid）；
    2. 普通封面 URL（走 cover_helper 智能入口，裸传会被 CDN 403）。
    """

    loaded = Signal(QImage)
    # 原始封面字节：下载弹窗「封面清晰化」直接复用这份图，不再重复联网取图。
    cover_bytes = Signal(bytes)

    def __init__(self, url: str, app_aid: str = "", title: str = "") -> None:
        super().__init__()
        self.url = str(url or "")
        self.app_aid = str(app_aid or "").strip()
        self.title = str(title or "")
        self.raw_bytes = b""
        _orphan_threads.register(self)
        self.finished.connect(lambda l=self: _release_hero_loader(l))

    def run(self) -> None:
        try:
            img = QImage()
            raw_bytes = b""
            if self.app_aid:
                # 文库8：官方大图优先，未命中再走 App API 二进制接口
                try:
                    from .wenku8_core.wenku8_official_cover import fetch_official_cover
                    official = fetch_official_cover(self.app_aid, self.title)
                    if official:
                        raw_bytes = official
                        img = QImage.fromData(official)
                except Exception:  # noqa: BLE001
                    pass
                if img.isNull():
                    from .wenku8_core.wenku8_app_api import fetch_cover_data
                    raw_bytes = fetch_cover_data(self.app_aid) or b""
                    img = QImage.fromData(raw_bytes) if raw_bytes else QImage()
            elif self.url:
                from .cover_helper import fetch_cover_smart
                raw_bytes = fetch_cover_smart(self.url, self.title) or b""
                img = QImage.fromData(raw_bytes) if raw_bytes else QImage()
            if not img.isNull():
                self.raw_bytes = raw_bytes
                if raw_bytes:
                    self.cover_bytes.emit(raw_bytes)
                self.loaded.emit(img)
        except Exception:  # noqa: BLE001 - 封面失败不影响下载弹窗主体
            pass


def _release_cover_hd_worker(worker: _CoverHDWorker) -> None:
    _orphan_threads.unregister(worker)
    try:
        worker.deleteLater()
    except RuntimeError:  # noqa: BLE001
        pass


class _CoverHDWorker(QThread):
    """封面高清化后台：以图搜图API / 下载URL图 / AI超分，均不阻塞 UI。"""

    done = Signal(str, str)     # (结果本地路径, 状态文案)；路径空=失败
    progress = Signal(int)      # 下载/超分进度 0-100
    status = Signal(str)        # 过程提示

    def __init__(self, mode: str, payload: str = "", parent=None,
                 target_long_edge: int = 0) -> None:
        super().__init__(parent)
        self.mode = mode        # api_search / url / upscale
        self.payload = payload
        self.target_long_edge = int(target_long_edge or 0)
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_cover_hd_worker(w))

    def run(self) -> None:
        try:
            from . import cover_hd
            if self.mode == "upscale":
                self.status.emit("正在准备超分工具（首次需下载约 43MB）…")
                out = cover_hd.upscale(
                    self.payload,
                    target_long_edge=self.target_long_edge,
                    progress_cb=lambda p: self.progress.emit(p),
                )
                if out and os.path.isfile(out):
                    self.done.emit(out, "AI 超分完成")
                else:
                    self.done.emit("", "超分失败：需 Vulkan 支持或下载失败，已保留原图")
            elif self.mode == "url":
                self.status.emit("正在下载高清图…")
                data = cover_hd.download_image(self.payload)
                path = cover_hd.save_bytes_as_cover(data, "pasted_url")
                self.done.emit(path, "已获取图片" if path else "下载失败：请检查地址")
            elif self.mode == "api_search":
                # payload = api_key；用当前书的封面小图去搜（路径由调用方塞进属性）
                src = getattr(self, "src_cover", "")
                self.status.emit("正在以图搜图…")
                cands = cover_hd.search_with_api(src, self.payload)
                if cands:
                    best = max(cands, key=lambda x: x.get("similarity", 0))
                    data = cover_hd.download_image(best.get("url", ""))
                    path = cover_hd.save_bytes_as_cover(data, "reverse")
                    self.done.emit(path, "以图搜图命中" if path else "命中但下载失败")
                else:
                    self.done.emit("", "未搜到结果，请用浏览器方式")
        except Exception:  # noqa: BLE001
            self.done.emit("", "处理失败，已保留原图")
        finally:
            self.progress.emit(100)


class _BookCoverEnhanceWorker(QThread):
    """一键清晰化「本书自带封面」：无需用户导入任何图片。

    流程：复用弹窗头图线程已缓存的原图（或兜底重新取一次）→
    已是官方大图则直接采用 → 否则本地 AI 超分 → 结果设为本次 EPUB 封面。
    任何失败都保留原封面并吞掉异常，绝不阻断下载。
    """

    done = Signal(str, str)     # (结果路径, 状态文案)；路径空=失败
    progress = Signal(int)
    status = Signal(str)

    def __init__(self, book: Dict[str, Any], source_path: str = "",
                 parent=None, target_long_edge: int = 0,
                 force: bool = False) -> None:
        super().__init__(parent)
        self.book = dict(book or {})
        self.source_path = str(source_path or "")
        self.target_long_edge = int(target_long_edge or 0)
        self.force = bool(force)
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_cover_hd_worker(w))

    def run(self) -> None:
        try:
            from . import cover_hd
            src = self.source_path
            if not (src and os.path.isfile(src)):
                self.status.emit("正在读取本书封面…")
                data = cover_hd.book_cover_bytes(self.book)
                src = cover_hd.save_bytes_as_cover(
                    data, f"book_{self.book.get('id', '')}")
            if not (src and os.path.isfile(src)):
                self.done.emit("", "未能读取本书封面，请稍后重试或用更多方式")
                return
            if cover_hd.is_hd_image(src) and not self.force:
                # 头图线程已经拿到官方大图（≥300×420），默认直接用；
                # 用户点「强制 AI 清晰化」按钮后即使尺寸达标也继续超分。
                self.done.emit(
                    src, "已获取到官方高清封面，默认跳过清晰化；想更清晰可点「强制 AI 清晰化」按钮")
                return
            if not cover_hd.supported():
                self.done.emit(src, "当前系统不支持 AI 清晰化，已保留本书原封面")
                return
            self.status.emit("正在 AI 清晰化本书封面…")
            out = cover_hd.upscale(
                src, target_long_edge=self.target_long_edge,
                progress_cb=lambda p: self.progress.emit(p),
                legacy_force=self.force)
            if out and os.path.isfile(out):
                self.done.emit(out, "本书封面已清晰化，将用作本次 EPUB 封面")
            else:
                self.done.emit(src, "清晰化失败，已保留原封面（需 Windows + Vulkan）")
        except Exception:  # noqa: BLE001
            self.done.emit("", "处理失败，已保留原封面")
        finally:
            self.progress.emit(100)


class _UserCoverEnhanceWorker(QThread):
    """把**用户自己导入的封面图**做 AI 超分（番茄/七猫用）。

    番茄的资源库里经常是压缩宣传图、七猫的用户自备图也可能偏糊。用户选好
    本地图后点「AI 清晰化」，这里在后台跑 Real-ESRGAN，完成后由调用方落盘
    为正式封面文件。失败一律保留原图（返回原路径），绝不阻断下载。
    """

    done = Signal(str, str)     # (结果路径, 状态文案)；路径=原图表示未清晰化
    progress = Signal(int)
    status = Signal(str)

    def __init__(self, src_path: str, parent=None,
                 target_long_edge: int = 0, force: bool = False) -> None:
        super().__init__(parent)
        self.src_path = str(src_path or "")
        self.target_long_edge = int(target_long_edge or 0)
        self.force = bool(force)
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_cover_hd_worker(w))

    def run(self) -> None:
        try:
            from . import cover_hd
            src = self.src_path
            if not (src and os.path.isfile(src)):
                self.done.emit("", "未找到图片文件，请重新选择")
                return
            if cover_hd.is_hd_image(src) and not self.force:
                self.done.emit(src, "这张图尺寸已达标（≥300×420），默认跳过；想更清晰可点「强制 AI 清晰化」按钮")
                return
            if not cover_hd.supported():
                self.done.emit(src, "当前系统不支持 AI 清晰化，已使用原图（仅 Windows + Vulkan 可用）")
                return
            self.status.emit("正在 AI 清晰化导入的图片…")
            out = cover_hd.upscale(
                src, target_long_edge=self.target_long_edge,
                progress_cb=lambda p: self.progress.emit(p),
                legacy_force=self.force)
            if out and os.path.isfile(out):
                self.done.emit(out, "已清晰化，将用作本次封面")
            else:
                self.done.emit(src, "清晰化失败，已使用原图（需 Windows + Vulkan）")
        except Exception:  # noqa: BLE001
            self.done.emit(self.src_path, "处理失败，已使用原图")
        # 注意：所有分支都已发 done，不再补发 progress(100)。
        # 否则番茄把进度与完成文案写在同一个标签时，100% 会把「已完成」
        # 覆盖成「正在清晰化 100%」，界面永远停在进行中。


class _BookCoverFetchEnhanceWorker(QThread):
    """七猫：取本书自带封面 → AI 超分（用户不需要导入任何图）。

    七猫没有文库8那套「官方高清大图」通道，自带封面就是 App 里那张压缩图，
    所以这里直接拿 OriginalCover 再超分，结果作为本次封面。
    """

    done = Signal(str, str)
    progress = Signal(int)
    status = Signal(str)

    def __init__(self, book: Dict[str, Any], parent=None,
                 target_long_edge: int = 0, force: bool = False) -> None:
        super().__init__(parent)
        self.book = dict(book or {})
        self.target_long_edge = int(target_long_edge or 0)
        self.force = bool(force)
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_cover_hd_worker(w))

    def run(self) -> None:
        try:
            from . import cover_hd
            self.status.emit("正在读取本书封面…")
            data = cover_hd.book_cover_bytes(self.book)
            src = cover_hd.save_bytes_as_cover(
                data, f"qimao_{self.book.get('id', '')}")
            if not (src and os.path.isfile(src)):
                self.done.emit("", "未能读取本书封面，请改用「导入自己的图片」")
                return
            if cover_hd.is_hd_image(src) and not self.force:
                self.done.emit(src, "本书封面尺寸已达标（≥300×420），默认跳过；想更清晰可点「强制 AI 清晰化」按钮")
                return
            if not cover_hd.supported():
                self.done.emit(src, "当前系统不支持 AI 清晰化，已使用本书原封面")
                return
            self.status.emit("正在 AI 清晰化本书封面…")
            out = cover_hd.upscale(
                src, target_long_edge=self.target_long_edge,
                progress_cb=lambda p: self.progress.emit(p),
                legacy_force=self.force)
            if out and os.path.isfile(out):
                self.done.emit(out, "本书封面已清晰化，将用作本次 EPUB 封面")
            else:
                self.done.emit(src, "清晰化失败，已使用本书原封面")
        except Exception:  # noqa: BLE001
            self.done.emit("", "处理失败，已使用默认封面")
        # 同 _UserCoverEnhanceWorker：不在 finally 补发 progress(100)，
        # 避免七猫状态标签被「正在清晰化 100%」覆盖掉完成文案。


def _release_catalog_worker(worker: QThread) -> None:
    """目录 worker 的统一回收钩子（文库8 / 哔哩共用）。

    只从全局孤儿集合摘除并 deleteLater；线程体已由 finished 信号保证结束，
    绝不在对话框 closeEvent 里对运行中的线程手动 deleteLater（会 abort 进程）。
    """
    _orphan_threads.unregister(worker)
    try:
        worker.deleteLater()
    except RuntimeError:  # noqa: BLE001 - C++ 对象已销毁
        pass


class _BiliCatalogWorker(QThread):
    """哔哩轻小说目录后台加载（仅分卷面板用）。

    与 _Wenku8CatalogWorker 结构一致：requestInterruption 协作取消、finished_run
    通知 UI、全局集合 + finished 自释放钩子管理生命周期。书源用 BiliBookSource，
    分卷分组复用 wenku8_volumes.group_volumes（纯函数，与书源无关）。
    """

    loaded = Signal(list)   # List[{"name":..., "count":..., "chapters":[...]}]
    failed = Signal(str)
    finished_run = Signal()

    def __init__(self, book_id: str, parent=None) -> None:
        # 不设 parent：宿主对话框销毁时不要连带销毁可能仍在运行的线程。
        super().__init__(parent)
        self.book_id = str(book_id)
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_catalog_worker(w))

    def run(self) -> None:
        source = None
        try:
            from gui.bili_core import BiliBookSource
            from gui.wenku8_core.wenku8_volumes import group_volumes
            source = BiliBookSource()
            session = source._session()
            catalog = source.fetch_catalog(self.book_id, session)
            if self.isInterruptionRequested():
                return
            volumes = group_volumes(catalog)
            self.loaded.emit(volumes)
        except Exception as exc:  # noqa: BLE001
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))
        finally:
            if source is not None:
                try:
                    source.close()  # 关闭浏览器兜底实例
                except Exception:  # noqa: BLE001
                    pass
            self.finished_run.emit()


class _Wenku8CatalogWorker(QThread):
    """文库8目录后台加载（仅分卷面板用）。

    严格遵循项目约定：用 requestInterruption 协作取消，不 terminate；
    结束发 finished_run 供 UI 更新状态。线程生命周期由全局集合 + finished
    自释放钩子管理，对话框 closeEvent 绝不主动 deleteLater 运行中的线程。
    """

    loaded = Signal(list)   # List[{"name":..., "count":..., "chapters":[...]}]
    failed = Signal(str)
    finished_run = Signal()

    def __init__(self, book_id: str, parent=None) -> None:
        # 不设 parent：宿主对话框销毁时不要连带销毁可能仍在运行的线程。
        super().__init__(parent)
        self.book_id = str(book_id)
        # 从创建起纳入全局追踪，结束时自动释放；否则对话框 closeEvent 后
        # 失去引用被销毁，运行中的线程触发进程级 abort。
        _orphan_threads.register(self)
        self.finished.connect(lambda w=self: _release_catalog_worker(w))

    def run(self) -> None:
        try:
            from plugins.wenku8_downloader_plugin import Wenku8BookSource
            from gui.wenku8_core.wenku8_volumes import group_volumes
            source = Wenku8BookSource()
            import requests
            catalog = source.fetch_catalog(self.book_id, requests.Session())
            if self.isInterruptionRequested():
                return
            volumes = group_volumes(catalog)
            self.loaded.emit(volumes)
        except Exception as exc:  # noqa: BLE001
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))
        finally:
            self.finished_run.emit()


class DownloadDialog(QDialog):
    """确认下载范围、文件名，并临时设置 EPUB 排版参数。

    接受 book 字典与全局默认（格式、模板、EPUB 各项），确认后通过
    options() 取参数；这些参数会透传给下载插件/内核，只影响本次下载。
    """

    def __init__(self, book: Dict[str, Any], fmt: str = "txt",
                 template: str = "", parent=None,
                 chapter_font: str = "", volume_font: str = "",
                 chapter_color: str = "", volume_color: str = "",
                 colorize_dialogue: bool = True, smart_art: bool = True,
                 chapter_hero: bool = False, hero_mode: str = "rotate",
                 hero_fixed: str = "", chapter_tail: bool = False,
                 tail_mode: str = "rotate", tail_fixed: str = "",
                 fixed_fmt: str = "", allow_cover: bool = False,
                 initial_cover_path: str = "") -> None:
        super().__init__(parent)
        # 兼容旧数据：七猫书（尤其书架/历史里的旧条目）常无 source 字段，
        # 而下载内核本就把空 source 当作 qimao（见 qimao 插件 source 兜底）。
        # 这里把空 source 规范化为 qimao，避免来源徽章显示成「书籍」、
        # 七猫封面 AI 超分分组不创建；番茄/文库8已有显式 source 不受影响。
        if not str(book.get("source", "") or "").strip():
            book["source"] = "qimao"
        self.book = book
        # GUI规则外部 EPUB 的原书封面：仅用于头图卡/封面分组初始预览，
        # 普通书源不会传，行为与旧版完全一致。
        self._initial_cover_path = str(initial_cover_path or "")
        self.setWindowTitle(tr("dlg.title"))
        self.setObjectName("downloadDialog")  # 局部美化样式锚点
        self.setMinimumWidth(560)

        # EPUB 排版默认值（来自全局设置，可在本次下载临时改）
        self._default_chapter_font = chapter_font or "builtin:mashan"
        self._default_volume_font = volume_font or "builtin:zhimang"
        self._default_chapter_color = chapter_color or CHAPTER_TITLE_COLOR
        self._default_volume_color = volume_color or VOLUME_TITLE_COLOR
        self.dlg_chapter_color = self._default_chapter_color
        self.dlg_volume_color = self._default_volume_color

        # 内容较多：整体放进滚动区，保证底部按钮始终可见
        outer = QVBoxLayout(self)
        content = QWidget()
        lay = QVBoxLayout(content)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        title = book.get("title", "")
        # 美化：书籍头图卡（封面缩略位 + 书名 + 来源/章节徽章），纯展示。
        hero = QFrame()
        hero.setObjectName("dlHero")
        hero_lay = QHBoxLayout(hero)
        hero_lay.setContentsMargins(12, 11, 12, 11)
        hero_lay.setSpacing(12)
        cover = QLabel(str(title or "书")[:1])
        cover.setObjectName("dlHeroCover")
        cover.setFixedSize(44, 60)
        cover.setAlignment(Qt.AlignCenter)
        hero_lay.addWidget(cover)
        # 异步加载真实封面：与搜索结果书卡同一通道，失败保留首字占位。
        # 这样下载弹窗顶部头图卡与书卡封面一致，不再是纯文字占位符。
        self._hero_cover = cover
        self._hero_cover_loader = None
        self._start_hero_cover(book, str(title or ""))
        hero_info = QVBoxLayout()
        hero_info.setSpacing(5)
        name_lbl = QLabel(tr("dlg.book", title=title))
        name_lbl.setObjectName("dlHeroTitle")
        name_lbl.setWordWrap(True)
        hero_info.addWidget(name_lbl)
        badges = QHBoxLayout()
        badges.setSpacing(6)
        src = str(book.get("source", "") or "")
        src_badge = QLabel({"wenku8": "文库8", "fanqie": "番茄", "qimao": "七猫",
                            "bilinovel": "哔哩", "gui_rule": tr("nav.gui_rule")
                            }.get(src, src or "书籍"))
        src_badge.setObjectName("dlBadgeSrc")
        badges.addWidget(src_badge)
        if book.get("chapter_count"):
            cnt_badge = QLabel(f"共 {book.get('chapter_count')} 章")
            cnt_badge.setObjectName("dlBadgeNum")
            badges.addWidget(cnt_badge)
        badges.addStretch()
        hero_info.addLayout(badges)
        hero_lay.addLayout(hero_info, 1)
        lay.addWidget(hero)

        # 分区标题：下载设置
        lay.addWidget(self._section_title("📥", "下载设置"))

        # 格式
        row_fmt = QHBoxLayout()
        fmt_label = QLabel(tr("dlg.format"))
        row_fmt.addWidget(fmt_label)
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItems(["txt", "chapter", "epub"])
        idx = self.fmt_combo.findText(fmt)
        if idx >= 0:
            self.fmt_combo.setCurrentIndex(idx)
        row_fmt.addWidget(self.fmt_combo)
        row_fmt.addStretch()
        lay.addLayout(row_fmt)
        # GUI规则：只做 EPUB，与 TXT 无关 → 锁死格式并解释原因，
        # 不给用户「选了 TXT 却仍出 EPUB」的错觉。其余调用方零影响。
        if fixed_fmt:
            self.fmt_combo.setCurrentText(fixed_fmt)
            self.fmt_combo.setEnabled(False)
            fmt_label.setText(tr("dlg.fixed_fmt_tip"))

        # 章节范围
        self.range_check = QCheckBox(tr("dlg.range_check"))
        lay.addWidget(self.range_check)
        row_range = QHBoxLayout()
        row_range.addWidget(QLabel(tr("dlg.from")))
        self.start_spin = QSpinBox()
        self.start_spin.setRange(1, 999999)
        self.start_spin.setValue(1)
        self.end_spin = QSpinBox()
        self.end_spin.setRange(1, 999999)
        self.end_spin.setValue(1)
        row_range.addWidget(self.start_spin)
        row_range.addWidget(QLabel(tr("dlg.to")))
        row_range.addWidget(self.end_spin)
        row_range.addWidget(QLabel(tr("dlg.chapter")))
        row_range.addStretch()
        lay.addLayout(row_range)
        self.start_spin.setEnabled(False)
        self.end_spin.setEnabled(False)
        self.range_check.toggled.connect(self.start_spin.setEnabled)
        self.range_check.toggled.connect(self.end_spin.setEnabled)

        # 分区标题：文件命名
        lay.addWidget(self._section_title("📝", "文件命名"))

        # 文件名模板
        row_tpl = QHBoxLayout()
        row_tpl.addWidget(QLabel(tr("dlg.filename")))
        self.template_edit = QLineEdit(template or "{title}")
        row_tpl.addWidget(self.template_edit)
        lay.addLayout(row_tpl)
        lay.addWidget(QLabel(tr("dlg.placeholders")))

        # ===== 官方信息修正（仅番茄书；App 端书名/封面比 Web 端新）=====
        self._official_group = None
        self.official_title_edit = None
        self.official_cover_edit = None
        self.official_cover_path = ""
        self.official_cover_label = None
        self.official_cover_preview = None
        self._official_cleared = False
        if str(book.get("source", "") or "") == "fanqie":
            from .fanqie_core.meta_override import get_override
            bid = str(book.get("id", "") or "")
            override = get_override(bid)
            self.official_cover_path = override.get("cover_path", "")
            grp = QGroupBox(tr("dlg.official_group"))
            g_lay = QVBoxLayout(grp)
            hint = QLabel(tr("dlg.official_hint2"))
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #888;")
            g_lay.addWidget(hint)
            row_ot = QHBoxLayout()
            row_ot.addWidget(QLabel(tr("dlg.official_title")))
            self.official_title_edit = QLineEdit(override.get("title", ""))
            self.official_title_edit.setPlaceholderText(str(book.get("title", "") or ""))
            row_ot.addWidget(self.official_title_edit, 1)
            g_lay.addLayout(row_ot)
            # 本地封面图（App「保存」得到的原图，推荐）
            self.fanqie_hd_status = None
            self._fanqie_hd_worker = None
            row_pick = QHBoxLayout()
            pick_btn = QPushButton(tr("dlg.official_pick"))
            pick_btn.clicked.connect(self._pick_official_cover)
            row_pick.addWidget(pick_btn)
            # AI 清晰化：把用户自己导入的那张图超分，结果直接替换本次封面
            self.fanqie_hd_btn = QPushButton(tr("dlg.hd_upscale_imported"))
            self.fanqie_hd_btn.setProperty("accent", "true")
            self.fanqie_hd_btn.setToolTip(tr("dlg.hd_upscale_imported_tip"))
            self.fanqie_hd_btn.clicked.connect(self._fanqie_upscale_imported)
            self.fanqie_hd_btn.setEnabled(bool(self.official_cover_path))
            row_pick.addWidget(self.fanqie_hd_btn)
            self.official_cover_label = QLabel(
                tr("dlg.official_cover_set") if self.official_cover_path
                else tr("dlg.official_cover_none"))
            self.official_cover_label.setStyleSheet("color: #888;")
            row_pick.addWidget(self.official_cover_label, 1)
            g_lay.addLayout(row_pick)
            self._add_hd_target_selector(g_lay, "fanqie_hd_target_combo")
            self._add_hd_force_button(
                g_lay, "fanqie_hd_force_btn",
                lambda: self._fanqie_upscale_imported(force=True))
            # 清晰化状态/进度（仅导入图片后可见）
            self.fanqie_hd_status = QLabel("")
            self.fanqie_hd_status.setWordWrap(True)
            self.fanqie_hd_status.setStyleSheet("color: #4da3ff; font-size: 11px;")
            self.fanqie_hd_status.setVisible(False)
            g_lay.addWidget(self.fanqie_hd_status)
            # 封面预览：选完即可看到实际用到的封面图，避免"选了没生效"的错觉
            self.official_cover_preview = QLabel()
            self.official_cover_preview.setObjectName("officialCoverPreview")
            self.official_cover_preview.setAlignment(Qt.AlignCenter)
            self.official_cover_preview.setFixedHeight(180)
            self.official_cover_preview.setStyleSheet(
                "border: 1px solid #555; border-radius: 6px; background: #222; color: #888;")
            g_lay.addWidget(self.official_cover_preview)
            self._refresh_cover_preview()
            # 封面网址（备用：能拿到图片直链时用）
            row_oc = QHBoxLayout()
            row_oc.addWidget(QLabel(tr("dlg.official_cover")))
            self.official_cover_edit = QLineEdit(override.get("cover_url", ""))
            self.official_cover_edit.setPlaceholderText("https://...")
            row_oc.addWidget(self.official_cover_edit, 1)
            g_lay.addLayout(row_oc)
            clear_btn = QPushButton(tr("dlg.official_clear"))
            clear_btn.clicked.connect(self._clear_official)
            g_lay.addWidget(clear_btn)
            lay.addWidget(grp)
            self._official_group = grp

        # ===== 封面高清化（文库8 / 哔哩：对本书自带封面做 AI 超分）=====
        # 文库8 因 Bangumi 严格匹配常失败、哔哩自带封面偏模糊，都给用户自助通道。
        self._hd_group = None
        self.hd_cover_path = ""          # 本次下载用的清晰化封面本地路径
        self.hd_source_path = ""         # 本书自带封面原图（头图线程缓存，供一键清晰化）
        self._hd_source_is_hd = False
        self.hd_cover_preview = None
        self.hd_status_label = None
        self.hd_url_edit = None
        self.hd_progress = None
        self._hd_worker = None       # 正在运行的清晰化线程，关闭弹窗时安全断连
        if str(book.get("source", "") or "") in ("wenku8", "bilinovel"):
            from . import cover_hd as _chd
            grp = QGroupBox(tr("dlg.hd_group"))
            g_lay = QVBoxLayout(grp)
            g_lay.setSpacing(8)
            hint = QLabel(tr("dlg.hd_hint"))
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #888;")
            g_lay.addWidget(hint)
            self._add_hd_target_selector(g_lay, "hd_target_combo")

            # ---- 主视觉区：预览 + 状态/进度 横向排列，节省高度 ----
            prev_row = QHBoxLayout()
            prev_row.setSpacing(12)
            self.hd_cover_preview = QLabel(tr("dlg.hd_none_short"))
            self.hd_cover_preview.setObjectName("hdCoverPreview")
            self.hd_cover_preview.setAlignment(Qt.AlignCenter)
            self.hd_cover_preview.setWordWrap(True)
            self.hd_cover_preview.setFixedSize(96, 132)
            self.hd_cover_preview.setStyleSheet(
                "border: 1px solid #555; border-radius: 6px; background: #222; color: #888;")
            prev_row.addWidget(self.hd_cover_preview, 0, Qt.AlignTop)
            info_col = QVBoxLayout()
            info_col.setSpacing(6)
            self.hd_status_label = QLabel(tr("dlg.hd_none"))
            self.hd_status_label.setStyleSheet("color: #c9c9d4;")
            self.hd_status_label.setWordWrap(True)
            info_col.addWidget(self.hd_status_label)
            self.hd_progress = QLabel("")
            self.hd_progress.setStyleSheet("color: #4da3ff; font-weight: 600;")
            info_col.addWidget(self.hd_progress)
            info_col.addStretch(1)
            prev_row.addLayout(info_col, 1)
            g_lay.addLayout(prev_row)

            # ---- 主操作：直接清晰化本书自带封面（强调按钮）----
            # 用户不需要导入任何图片：头图加载线程已缓存本书原图，点一下即可。
            enhance_btn = QPushButton(tr("dlg.hd_enhance"))
            enhance_btn.setProperty("accent", "true")
            enhance_btn.setToolTip(tr("dlg.hd_enhance_tip"))
            enhance_btn.clicked.connect(self._hd_enhance_current)
            g_lay.addWidget(enhance_btn)
            self._add_hd_force_button(
                g_lay, "hd_force_btn",
                lambda: self._hd_enhance_current(force=True))

            # ---- 单独下载封面到本地图片文件（与 EPUB 封面无关）----
            save_btn = QPushButton(tr("dlg.hd_save"))
            save_btn.setObjectName("hdSaveBtn")
            save_btn.setToolTip(tr("dlg.hd_save_tip"))
            save_btn.clicked.connect(self._hd_save_cover)
            g_lay.addWidget(save_btn)

            # ---- 次要方式：折叠在「更多方式」里，弱化以保持主次分明 ----
            more_toggle = QPushButton(tr("dlg.hd_more"))
            more_toggle.setObjectName("hdMoreToggle")
            more_toggle.setCheckable(True)
            more_toggle.setChecked(False)
            more_toggle.clicked.connect(self._hd_toggle_more)
            g_lay.addWidget(more_toggle)

            self._hd_more_widget = QWidget()
            more_lay = QVBoxLayout(self._hd_more_widget)
            more_lay.setContentsMargins(0, 0, 0, 0)
            more_lay.setSpacing(7)
            self._hd_more_widget.setVisible(False)

            # URL 行
            row_url = QHBoxLayout()
            self.hd_url_edit = QLineEdit()
            self.hd_url_edit.setPlaceholderText(tr("dlg.hd_url_ph"))
            row_url.addWidget(self.hd_url_edit, 1)
            url_btn = QPushButton(tr("dlg.hd_get_url"))
            url_btn.clicked.connect(self._hd_from_url)
            row_url.addWidget(url_btn)
            more_lay.addLayout(row_url)

            # 识图引擎 + 打开浏览器（次要，放第二行）
            row_rev = QHBoxLayout()
            row_rev.addWidget(QLabel(tr("dlg.hd_engine")))
            self.hd_engine_combo = QComboBox()
            for key, (label, _url) in _chd.REVERSE_ENGINES.items():
                self.hd_engine_combo.addItem(label, key)
            row_rev.addWidget(self.hd_engine_combo, 1)
            rev_btn = QPushButton(tr("dlg.hd_reverse"))
            rev_btn.clicked.connect(self._hd_open_reverse)
            row_rev.addWidget(rev_btn)
            more_lay.addLayout(row_rev)

            # 辅助：仅选本地图（不超分）/ 手动超分 / 清除
            row_tools = QHBoxLayout()
            pick_btn = QPushButton(tr("dlg.hd_pick"))
            pick_btn.clicked.connect(self._hd_pick_local)
            row_tools.addWidget(pick_btn)
            up_btn = QPushButton(tr("dlg.hd_upscale"))
            up_btn.clicked.connect(self._hd_upscale)
            row_tools.addWidget(up_btn)
            clear_btn = QPushButton(tr("dlg.hd_clear"))
            clear_btn.clicked.connect(self._hd_clear)
            row_tools.addWidget(clear_btn)
            more_lay.addLayout(row_tools)

            g_lay.addWidget(self._hd_more_widget)

            lay.addWidget(grp)
            self._hd_group = grp

        # ===== 封面清晰化（七猫：直接用本书原封面做 AI 超分）=====
        # 七猫没有文库8那套官方大图通道，自带封面往往就是 App 里的压缩图。
        # 七猫是本地自有书源，不需要用户导入任何图片：点一下直接取本书原封面
        # 超分，结果用作本次 EPUB 封面。
        self._qimao_hd_group = None
        self.qimao_hd_path = ""          # 本次下载用的七猫封面路径
        self.qimao_hd_preview = None
        self.qimao_hd_status = None
        self.qimao_hd_progress = None
        self._qimao_hd_worker = None
        if str(book.get("source", "") or "") == "qimao":
            grp = QGroupBox(tr("dlg.qimao_hd_group"))
            q_lay = QVBoxLayout(grp)
            q_lay.setSpacing(8)
            hint = QLabel(tr("dlg.qimao_hd_hint"))
            hint.setWordWrap(True)
            hint.setStyleSheet("color: #888;")
            q_lay.addWidget(hint)
            self._add_hd_target_selector(q_lay, "qimao_hd_target_combo")

            prev_row = QHBoxLayout()
            prev_row.setSpacing(12)
            self.qimao_hd_preview = QLabel(tr("dlg.hd_none_short"))
            self.qimao_hd_preview.setObjectName("qimaoHdPreview")
            self.qimao_hd_preview.setAlignment(Qt.AlignCenter)
            self.qimao_hd_preview.setWordWrap(True)
            self.qimao_hd_preview.setFixedSize(96, 132)
            self.qimao_hd_preview.setStyleSheet(
                "border: 1px solid #555; border-radius: 6px; background: #222; color: #888;")
            prev_row.addWidget(self.qimao_hd_preview, 0, Qt.AlignTop)
            info_col = QVBoxLayout()
            info_col.setSpacing(6)
            self.qimao_hd_status = QLabel(tr("dlg.qimao_hd_none"))
            self.qimao_hd_status.setStyleSheet("color: #c9c9d4;")
            self.qimao_hd_status.setWordWrap(True)
            info_col.addWidget(self.qimao_hd_status)
            self.qimao_hd_progress = QLabel("")
            self.qimao_hd_progress.setStyleSheet("color: #4da3ff; font-weight: 600;")
            info_col.addWidget(self.qimao_hd_progress)
            info_col.addStretch(1)
            prev_row.addLayout(info_col, 1)
            q_lay.addLayout(prev_row)

            # 唯一主操作：对本书原封面一键清晰化（不需要导入任何图）
            q_enhance = QPushButton(tr("dlg.qimao_hd_enhance"))
            q_enhance.setProperty("accent", "true")
            q_enhance.setToolTip(tr("dlg.qimao_hd_enhance_tip"))
            q_enhance.clicked.connect(self._qimao_hd_enhance_book)
            q_lay.addWidget(q_enhance)
            self._add_hd_force_button(
                q_lay, "qimao_hd_force_btn",
                lambda: self._qimao_hd_enhance_book(force=True))

            q_clear = QPushButton(tr("dlg.hd_clear"))
            q_clear.clicked.connect(self._qimao_hd_clear)
            q_lay.addWidget(q_clear)

            lay.addWidget(grp)
            self._qimao_hd_group = grp

        # 分区标题：EPUB 排版
        lay.addWidget(self._section_title("✨", tr("dlg.epub_section")))

        # ===== EPUB 排版选项（仅 EPUB 生效，只影响本次下载）=====
        epub_group = QGroupBox(tr("dlg.epub_group"))
        epub_lay = QVBoxLayout(epub_group)
        hint = QLabel(tr("dlg.epub_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888;")
        epub_lay.addWidget(hint)

        # 本次重建使用的 EPUB 封面：仅 GUI规则页开放（allow_cover），
        # 其它内核的对话框完全不显示这一行，options 也不多出字段。
        self._cover_path = ""
        self._gui_rule_cover_worker = None
        if allow_cover:
            # 原书封面先落到持久缓存，再作为本次默认封面：既能立刻预览，
            # 也能直接复用 AI 清晰化，用户点「清除」才恢复"沿用原书封面"。
            initial = self._initial_cover_path
            if initial and os.path.isfile(initial) and not QPixmap(initial).isNull():
                self._cover_path = initial
            cover_grp = QGroupBox(tr("dlg.cover_group"))
            c_lay = QVBoxLayout(cover_grp)
            c_lay.setSpacing(8)
            c_hint = QLabel(tr("dlg.cover_hint"))
            c_hint.setWordWrap(True)
            c_hint.setStyleSheet("color: #888;")
            c_lay.addWidget(c_hint)

            # 选图 + AI 清晰化（与番茄同一套 _UserCoverEnhanceWorker）
            row_pick = QHBoxLayout()
            self.btn_choose_cover = QPushButton(tr("dlg.cover_choose"))
            self.btn_choose_cover.clicked.connect(self._choose_cover)
            row_pick.addWidget(self.btn_choose_cover)
            self.btn_cover_upscale = QPushButton(tr("dlg.hd_upscale_imported"))
            self.btn_cover_upscale.setProperty("accent", "true")
            self.btn_cover_upscale.setToolTip(tr("dlg.hd_upscale_imported_tip"))
            self.btn_cover_upscale.clicked.connect(self._gui_rule_upscale_cover)
            self.btn_cover_upscale.setEnabled(False)
            row_pick.addWidget(self.btn_cover_upscale)
            row_pick.addStretch(1)
            c_lay.addLayout(row_pick)

            self._add_hd_target_selector(c_lay, "gui_rule_hd_target_combo")
            self._add_hd_force_button(
                c_lay, "gui_rule_hd_force_btn",
                lambda: self._gui_rule_upscale_cover(force=True))

            # 状态 / 进度与路径（只读）
            self.cover_hd_status = QLabel("")
            self.cover_hd_status.setWordWrap(True)
            self.cover_hd_status.setStyleSheet("color: #4da3ff; font-size: 11px;")
            c_lay.addWidget(self.cover_hd_status)
            self.cover_path_edit = QLineEdit()
            self.cover_path_edit.setReadOnly(True)
            self.cover_path_edit.setPlaceholderText(tr("dlg.cover_placeholder"))
            if self._cover_path:
                self.cover_path_edit.setText(self._cover_path)
                self.btn_cover_upscale.setEnabled(True)
            c_lay.addWidget(self.cover_path_edit)

            # 封面展示页：选完/超分完立刻看到实际将用到的封面
            self.cover_preview = QLabel(tr("dlg.official_cover_none"))
            self.cover_preview.setObjectName("guiRuleCoverPreview")
            self.cover_preview.setAlignment(Qt.AlignCenter)
            self.cover_preview.setWordWrap(True)
            self.cover_preview.setFixedHeight(180)
            self.cover_preview.setStyleSheet(
                "border: 1px solid #555; border-radius: 6px; "
                "background: #222; color: #888;")
            c_lay.addWidget(self.cover_preview)
            if self._cover_path:
                self._refresh_cover_preview_gui_rule()

            self.btn_clear_cover = QPushButton(tr("dlg.cover_clear"))
            self.btn_clear_cover.clicked.connect(self._clear_cover)
            c_lay.addWidget(self.btn_clear_cover)
            epub_lay.addWidget(cover_grp)

        # 章名字体
        row_ch_font = QHBoxLayout()
        row_ch_font.addWidget(QLabel(tr("dlg.chapter_font")))
        self.dlg_chapter_font = QComboBox()
        for value, label in font_combo_items():
            self.dlg_chapter_font.addItem(label, value)
        idx = self.dlg_chapter_font.findData(self._default_chapter_font)
        if idx >= 0:
            self.dlg_chapter_font.setCurrentIndex(idx)
        row_ch_font.addWidget(self.dlg_chapter_font, 1)
        epub_lay.addLayout(row_ch_font)

        # 卷名字体
        row_vol_font = QHBoxLayout()
        row_vol_font.addWidget(QLabel(tr("dlg.volume_font")))
        self.dlg_volume_font = QComboBox()
        self.dlg_volume_font.addItem(tr("dlg.font_auto"), "__auto__")
        for value, label in font_combo_items():
            self.dlg_volume_font.addItem(label, value)
        idx = self.dlg_volume_font.findData(self._default_volume_font)
        if idx >= 0:
            self.dlg_volume_font.setCurrentIndex(idx)
        row_vol_font.addWidget(self.dlg_volume_font, 1)
        epub_lay.addLayout(row_vol_font)

        # 章名 / 卷名颜色：改为与字体一致的下拉框（预设色块 + 自定义）
        row_ch_color = QHBoxLayout()
        row_ch_color.addWidget(QLabel(tr("set.chapter_color")))
        self.dlg_chapter_color_combo = self._build_color_combo(
            self._default_chapter_color)
        self.dlg_chapter_color_combo.currentIndexChanged.connect(
            lambda _: self._on_color_changed("chapter"))
        row_ch_color.addWidget(self.dlg_chapter_color_combo, 1)
        epub_lay.addLayout(row_ch_color)

        row_vol_color = QHBoxLayout()
        row_vol_color.addWidget(QLabel(tr("set.volume_color")))
        self.dlg_volume_color_combo = self._build_color_combo(
            self._default_volume_color)
        self.dlg_volume_color_combo.currentIndexChanged.connect(
            lambda _: self._on_color_changed("volume"))
        row_vol_color.addWidget(self.dlg_volume_color_combo, 1)
        epub_lay.addLayout(row_vol_color)

        # 人物对话彩色高亮
        self.colorize_check = QCheckBox(tr("set.epub_colorize"))
        self.colorize_check.setChecked(bool(colorize_dialogue))
        self.colorize_check.setToolTip(tr("set.epub_colorize_tip"))
        epub_lay.addWidget(self.colorize_check)

        # 智能选题预设
        self.smart_art_check = QCheckBox(tr("set.epub_smart_art"))
        self.smart_art_check.setChecked(bool(smart_art))
        self.smart_art_check.setToolTip(tr("set.epub_smart_art_tip"))
        epub_lay.addWidget(self.smart_art_check)
        smart_hint = QLabel(tr("set.epub_smart_art_hint"))
        smart_hint.setWordWrap(True)
        smart_hint.setStyleSheet("color: #888;")
        epub_lay.addWidget(smart_hint)

        # 章首题图（原神祈愿立绘）
        self.hero_check = QCheckBox(tr("set.epub_hero"))
        self.hero_check.setChecked(bool(chapter_hero))
        self.hero_check.setToolTip(tr("set.epub_hero_tip"))
        self.hero_check.toggled.connect(self._sync_hero_ui)
        epub_lay.addWidget(self.hero_check)
        row_hero = QHBoxLayout()
        row_hero.addWidget(QLabel(tr("set.epub_hero_mode")))
        self.hero_mode_combo = QComboBox()
        self.hero_mode_combo.addItem(tr("set.epub_hero_rotate"), "rotate")
        self.hero_mode_combo.addItem(tr("set.epub_hero_fixed"), "fixed")
        mi = self.hero_mode_combo.findData(str(hero_mode or "rotate"))
        self.hero_mode_combo.setCurrentIndex(max(0, mi))
        self.hero_fixed_combo = self._build_fixed_combo("genshin", hero_fixed)
        self.hero_mode_combo.currentIndexChanged.connect(self._sync_hero_ui)
        row_hero.addWidget(self.hero_mode_combo)
        row_hero.addWidget(self.hero_fixed_combo, 1)
        epub_lay.addLayout(row_hero)

        # 章末尾图（原神地理志风景）
        self.tail_check = QCheckBox(tr("set.epub_tail"))
        self.tail_check.setChecked(bool(chapter_tail))
        self.tail_check.setToolTip(tr("set.epub_tail_tip"))
        self.tail_check.toggled.connect(self._sync_tail_ui)
        epub_lay.addWidget(self.tail_check)
        row_tail = QHBoxLayout()
        row_tail.addWidget(QLabel(tr("set.epub_tail_mode")))
        self.tail_mode_combo = QComboBox()
        self.tail_mode_combo.addItem(tr("set.epub_tail_rotate"), "rotate")
        self.tail_mode_combo.addItem(tr("set.epub_tail_fixed"), "fixed")
        ti = self.tail_mode_combo.findData(str(tail_mode or "rotate"))
        self.tail_mode_combo.setCurrentIndex(max(0, ti))
        self.tail_fixed_combo = self._build_fixed_combo("genshin_geo", tail_fixed)
        self.tail_mode_combo.currentIndexChanged.connect(self._sync_tail_ui)
        row_tail.addWidget(self.tail_mode_combo)
        row_tail.addWidget(self.tail_fixed_combo, 1)
        epub_lay.addLayout(row_tail)

        self._sync_hero_ui()
        self._sync_tail_ui()
        # 记住分组以便随格式显隐：选 txt/chapter 时整块折叠，避免用户以为
        # 这些排版项对当前格式也生效（此前它们一直显示，改了却毫无效果）。
        self._epub_group = epub_group
        self._sync_epub_group_visibility()
        lay.addWidget(epub_group)

        # ===== 分卷导出（仅文库8；番茄/七猫完全不显示本面板）=====
        # 效果图对应：整本导出 / 按卷分文件 / 仅导出所选卷 + 卷目录勾选 + 格式。
        self._volume_worker = None
        self._build_volume_panel(lay)

        # 预览
        self.preview = QLabel()
        self.preview.setStyleSheet("color: #888;")
        lay.addWidget(self.preview)
        self._update_preview()
        self.template_edit.textChanged.connect(self._update_preview)
        self.range_check.toggled.connect(self._update_preview)
        self.start_spin.valueChanged.connect(self._update_preview)
        self.end_spin.valueChanged.connect(self._update_preview)
        self.fmt_combo.currentTextChanged.connect(self._update_preview)
        self.fmt_combo.currentTextChanged.connect(
            lambda _t: self._sync_epub_group_visibility())

        # 按钮
        btns = QHBoxLayout()
        ok = QPushButton("＋ " + tr("dlg.ok"))
        ok.setDefault(True)
        ok.setProperty("accent", "true")  # 主按钮：淡紫渐变强调
        ok.clicked.connect(self.accept)
        cancel = QPushButton(tr("dlg.cancel"))
        cancel.clicked.connect(self.reject)
        btns.addStretch()
        btns.addWidget(cancel)
        btns.addWidget(ok)
        outer.addLayout(btns)

        self._apply_beauty_style()

    def _apply_beauty_style(self) -> None:
        """局部美化样式：仅作用于 objectName=downloadDialog 的子控件树。

        只改视觉（配色/圆角/间距/头图卡），不改任何控件类型、objectName 语义、
        信号连接与 options() 输出，确保下载行为零回归。
        """
        self.setStyleSheet("""
            QDialog#downloadDialog { background: #1c1d24; }
            /* 滚动区与其内容容器需显式深色，否则 setStyleSheet 覆盖全局后回退浅色 */
            QDialog#downloadDialog QScrollArea { background: #1c1d24; border: none; }
            QDialog#downloadDialog QScrollArea > QWidget { background: #1c1d24; }
            QDialog#downloadDialog QScrollArea > QWidget > QWidget { background: #1c1d24; }
            QDialog#downloadDialog QLabel { color: #b9b9c4; font-size: 12.5px; }

            /* 书籍头图卡 */
            QFrame#dlHero {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #2b2738, stop:1 #24242e);
                border: 1px solid #3d3550; border-left: 3px solid #B39DDB;
                border-radius: 10px;
            }
            QLabel#dlHeroCover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #7E6AA6, stop:1 #3a2f52);
                color: #f0eafb; font-size: 20px; font-weight: 700;
                border-radius: 5px;
            }
            QLabel#dlHeroTitle { color: #f2eefb; font-size: 15px; font-weight: 700; }
            QLabel#dlBadgeSrc {
                color: #d3c2f4; background: rgba(179,157,219,.2);
                border: 1px solid rgba(179,157,219,.35);
                border-radius: 20px; padding: 2px 9px; font-size: 10.5px;
            }
            QLabel#dlBadgeNum {
                color: #9fd7a3; background: rgba(129,199,132,.14);
                border: 1px solid rgba(129,199,132,.3);
                border-radius: 20px; padding: 2px 9px; font-size: 10.5px;
            }

            /* 分区标题 */
            QFrame#dlSectionTitle { background: transparent; }
            QLabel#dlSectionIcon {
                background: rgba(179,157,219,.16); border-radius: 6px;
                padding: 2px 4px; font-size: 12px;
            }
            QLabel#dlSectionText { color: #dcd3f0; font-size: 12.5px; font-weight: 600; }
            QLabel#dlSectionNote { color: #8d8d99; font-size: 10.5px; }

            /* 分组框更贴合卡片风格 */
            QGroupBox {
                background: #21222a; border: 1px solid #32323b;
                border-radius: 9px; margin-top: 12px; padding: 10px 12px 12px;
            }
            QGroupBox::title {
                color: #dcd3f0; font-size: 12.5px; font-weight: 600;
                subcontrol-origin: margin; left: 12px; padding: 0 5px;
            }

            /* 主按钮：淡紫渐变 */
            QPushButton[accent="true"] {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
                    stop:0 #B39DDB, stop:1 #7E6AA6);
                color: #fff; font-weight: 600; border: none;
                border-radius: 8px; padding: 9px 20px;
            }
            /* 封面高清化：次要方式折叠按钮，轻量、不抢主操作 */
            QPushButton#hdMoreToggle {
                background: transparent; color: #9b8fc4;
                border: none; text-align: left; padding: 4px 0;
                font-size: 12px;
            }
            QPushButton#hdMoreToggle:hover { color: #c4b5e8; }
        """)

    # ---------- 分卷导出（文库8 / 哔哩轻小说） ----------
    def _build_volume_panel(self, parent_layout: QVBoxLayout) -> None:
        """文库8 / 哔哩轻小说分卷面板；其他书源直接返回，界面零变化。

        哔哩为单独适配版：面板与文库8完全一致（整本 / 按卷分文件 / 仅所选卷），
        只把目录来源换成 BiliBookSource，正文由书源缓存保证只抓一次。
        """
        self._volume_group = None
        self._vol_tree = None
        self._vol_mode_group = None
        self._vol_radio_whole = None
        source_key = str(self.book.get("source", "") or "")
        if source_key not in ("wenku8", "bilinovel"):
            return
        source_label = "文库8" if source_key == "wenku8" else "哔哩轻小说"

        grp = QGroupBox(f"分卷导出（{source_label}）")
        g_lay = QVBoxLayout(grp)

        # 三种模式：单选，默认整本（与旧行为一致）
        self._vol_radio_whole = QRadioButton("整本导出（一个文件）")
        self._vol_radio_per = QRadioButton("按卷分文件（每卷一个文件）")
        self._vol_radio_selected = QRadioButton("仅导出所选卷")
        self._vol_radio_whole.setChecked(True)
        self._vol_mode_group = QButtonGroup(self)
        for i, r in enumerate((self._vol_radio_whole, self._vol_radio_per,
                               self._vol_radio_selected)):
            self._vol_mode_group.addButton(r, i)
            g_lay.addWidget(r)

        hint = QLabel("勾选要导出的卷（仅「仅导出所选卷」模式生效）；正文只抓取一次。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #888;")
        g_lay.addWidget(hint)

        # 卷目录树：顶层=卷（带勾选），子层=章节名（不可勾选，仅展示）
        self._vol_tree = QTreeWidget()
        self._vol_tree.setHeaderLabels(["卷 / 章节", "章节数"])
        self._vol_tree.setColumnWidth(0, 320)
        self._vol_tree.setMinimumHeight(160)
        self._vol_tree.setMaximumHeight(240)
        g_lay.addWidget(self._vol_tree)

        self._vol_status = QLabel("正在加载卷目录…")
        self._vol_status.setStyleSheet("color: #888;")
        g_lay.addWidget(self._vol_status)

        parent_layout.addWidget(grp)
        self._volume_group = grp

        # 后台取目录：失败只提示、不阻塞下载（仍可整本导出）
        # 不设 QObject parent：由本对话框手动管理其生命周期（closeEvent 中
        # requestInterruption + wait + deleteLater），避免 Qt 对象树提前析构
        # 造成 "shared QObject was deleted directly"。
        # 按书源选 worker：文库8用 Wenku8BookSource，哔哩用 BiliBookSource。
        worker_cls = (_Wenku8CatalogWorker if source_key == "wenku8"
                      else _BiliCatalogWorker)
        worker = worker_cls(self.book.get("id", ""))
        worker.loaded.connect(self._on_volume_catalog)
        worker.failed.connect(self._on_volume_catalog_failed)
        worker.finished_run.connect(self._on_volume_worker_done)
        self._volume_worker = worker
        worker.start()

    def _on_volume_catalog(self, volumes: list) -> None:
        if self._vol_tree is None:
            return
        self._vol_tree.clear()
        for v in volumes:
            top = QTreeWidgetItem(self._vol_tree, [
                str(v.get("name") or "卷"), f"{int(v.get('count', 0))} 章"])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable)
            top.setCheckState(0, Qt.Checked)
            top.setData(0, Qt.UserRole, str(v.get("name") or ""))
            for ch in (v.get("chapters") or [])[:500]:
                child = QTreeWidgetItem(top, [str(ch.get("title") or ""), ""])
                child.setFlags(child.flags() & ~Qt.ItemIsUserCheckable)
            top.setExpanded(False)
        self._vol_status.setText(
            f"已加载 {len(volumes)} 卷；正文只抓取一次，按卷导出不重复下载。" if volumes
            else "未解析到卷目录，将按整本导出。")

    def _on_volume_catalog_failed(self, msg: str) -> None:
        if self._vol_status is not None:
            self._vol_status.setText("卷目录加载失败（不影响整本导出）：" + str(msg)[:80])
        if self._vol_radio_selected is not None:
            self._vol_radio_selected.setEnabled(False)

    def _on_volume_worker_done(self) -> None:
        # 线程体已结束，只清空 UI 侧引用。对象回收交给 worker 的 finished
        # 自释放钩子（见 _release_catalog_worker），此处绝不 deleteLater，
        # 避免与 closeEvent 的双重回收 / 误删运行中线程。
        self._volume_worker = None

    def _selected_volume_names(self) -> list:
        if self._vol_tree is None:
            return []
        names = []
        for i in range(self._vol_tree.topLevelItemCount()):
            item = self._vol_tree.topLevelItem(i)
            if item.checkState(0) == Qt.Checked:
                name = str(item.data(0, Qt.UserRole) or item.text(0) or "")
                if name:
                    names.append(name)
        return names

    @staticmethod
    def _section_title(icon: str, text: str, note: str = "") -> QFrame:
        """分区小标题：图标 + 标题（+ 右侧弱提示），纯展示、零行为改动。"""
        bar = QFrame()
        bar.setObjectName("dlSectionTitle")
        h = QHBoxLayout(bar)
        h.setContentsMargins(2, 6, 2, 3)
        h.setSpacing(7)
        ic = QLabel(icon)
        ic.setObjectName("dlSectionIcon")
        h.addWidget(ic)
        t = QLabel(text)
        t.setObjectName("dlSectionText")
        h.addWidget(t)
        if note:
            n = QLabel(note)
            n.setObjectName("dlSectionNote")
            h.addWidget(n)
        h.addStretch()
        return bar

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 约定
        # 对话框关闭时协作取消后台取目录线程。关键：绝不 deleteLater 一个
        # 可能仍在运行的 QThread（会 abort 整个进程，且表现为第二次关闭才崩）。
        # 只断开回连到本对话框的信号、请求中断，并给一点时间自然结束；
        # 线程对象的回收统一交给 gui.orphan_threads 登记表 + finished 自释放钩子。
        # 头图卡封面加载线程：只断开回连本对话框的信号，线程对象同样交给
        # gui.orphan_threads，绝不手动 deleteLater。
        hero_loader = getattr(self, "_hero_cover_loader", None)
        self._hero_cover_loader = None
        if hero_loader is not None:
            for sig in (getattr(hero_loader, "loaded", None),
                        getattr(hero_loader, "cover_bytes", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):  # noqa: BLE001
                    pass
        for worker_attr in ("_hd_worker", "_gui_rule_cover_worker"):
            hd_worker = getattr(self, worker_attr, None)
            setattr(self, worker_attr, None)
            if hd_worker is not None:
                for sig in (getattr(hd_worker, "done", None),
                            getattr(hd_worker, "status", None),
                            getattr(hd_worker, "progress", None)):
                    if sig is None:
                        continue
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):  # noqa: BLE001
                        pass
        worker = getattr(self, "_volume_worker", None)
        self._volume_worker = None
        if worker is not None:
            for sig in (getattr(worker, "loaded", None),
                        getattr(worker, "failed", None),
                        getattr(worker, "finished_run", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):  # noqa: BLE001
                    pass
            try:
                worker.requestInterruption()
                if worker.isRunning():
                    # 短等即可：网络线程可能不响应中断，超时也不手动删除。
                    # 全局集合持有引用，线程跑完 finished 时自行释放。
                    worker.wait(1500)
            except RuntimeError:  # noqa: BLE001
                pass
        super().closeEvent(event)

    # ---------- 标题颜色下拉 ----------
    @staticmethod
    def _build_color_combo(value: str) -> QComboBox:
        """构建颜色下拉：预设色块 + 自定义项，并回填当前值。"""
        combo = QComboBox()
        for preset, i18n_key in TITLE_COLOR_PRESETS:
            combo.addItem(color_swatch_icon(preset), tr(i18n_key), preset)
        combo.addItem(tr("set.color_custom"), "__custom__")
        DownloadDialog._set_color_combo(combo, value)
        return combo

    @staticmethod
    def _set_color_combo(combo: QComboBox, value: str) -> None:
        """回填颜色下拉；预设外的值动态插一项（放在“自定义”之前）。"""
        idx = combo.findData(value)
        if idx < 0:
            combo.insertItem(combo.count() - 1,
                             color_swatch_icon(value), value, value)
            idx = combo.findData(value)
        combo.blockSignals(True)
        combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def _on_color_changed(self, which: str) -> None:
        """颜色下拉变更；选“自定义”则弹取色器。"""
        if which == "chapter":
            combo = self.dlg_chapter_color_combo
            fallback = self._default_chapter_color
        else:
            combo = self.dlg_volume_color_combo
            fallback = self._default_volume_color
        value = str(combo.currentData() or "")
        if value == "__custom__":
            base = fallback if not fallback.startswith("linear:") else "#c62828"
            c = QColorDialog.getColor(QColor(base), self, tr("set.color_pick_title"))
            if not c.isValid():
                current = (self.dlg_chapter_color if which == "chapter"
                           else self.dlg_volume_color)
                self._set_color_combo(combo, current)
                return
            value = c.name()
            self._set_color_combo(combo, value)
        if which == "chapter":
            self.dlg_chapter_color = value
        else:
            self.dlg_volume_color = value

    # ---------- 固定题图 / 尾图下拉 ----------
    @staticmethod
    def _build_fixed_combo(library: str, selected: str) -> QComboBox:
        combo = QComboBox()
        try:
            from . import chapter_hero as _hero
            for item in _hero.available_heroes(library):
                combo.addItem(item["zh"], item["key"])
        except Exception:  # noqa: BLE001 - 图库缺失时留空下拉，不影响下载
            pass
        idx = combo.findData(str(selected or ""))
        combo.setCurrentIndex(max(0, idx))
        return combo

    def _sync_hero_ui(self) -> None:
        """题图开启且方式为“固定一张”时，才启用固定图下拉。"""
        on = self.hero_check.isChecked()
        fixed = self.hero_mode_combo.currentData() == "fixed"
        self.hero_mode_combo.setEnabled(on)
        self.hero_fixed_combo.setEnabled(on and fixed)

    def _sync_tail_ui(self) -> None:
        """尾图开启且方式为“固定一张”时，才启用固定图下拉。"""
        on = self.tail_check.isChecked()
        fixed = self.tail_mode_combo.currentData() == "fixed"
        self.tail_mode_combo.setEnabled(on)
        self.tail_fixed_combo.setEnabled(on and fixed)

    def _set_cover_status(self, text: str) -> None:
        if getattr(self, "cover_hd_status", None) is not None:
            self.cover_hd_status.setText(text)

    def _refresh_cover_preview_gui_rule(self) -> None:
        """GUI规则封面展示页：显示本次将实际用到的那张图。"""
        preview = getattr(self, "cover_preview", None)
        if preview is None:
            return
        path = self._cover_path
        if path and os.path.isfile(path):
            pixmap = QPixmap(path)
            if not pixmap.isNull():
                scaled = pixmap.scaled(
                    max(80, preview.width() - 8), 172,
                    Qt.KeepAspectRatio, Qt.SmoothTransformation)
                preview.setPixmap(scaled)
                return
        preview.setText(tr("dlg.official_cover_none"))

    def _choose_cover(self) -> None:
        """GUI规则：本次重建改用指定的本地图片作 EPUB 封面（选完即预览）。"""
        from . import filedialogs as _fd
        path = _fd.open_file(
            self, tr("dlg.cover_choose"), "",
            "图片文件 (*.png *.jpg *.jpeg *.webp *.gif *.bmp);;所有文件 (*.*)",
        )
        if not path:
            return
        self._cover_path = str(path)
        if hasattr(self, "cover_path_edit"):
            self.cover_path_edit.setText(self._cover_path)
        if hasattr(self, "btn_cover_upscale"):
            self.btn_cover_upscale.setEnabled(True)
        self._set_cover_status("")
        self._refresh_cover_preview_gui_rule()

    def _clear_cover(self) -> None:
        self._cover_path = ""
        if hasattr(self, "cover_path_edit"):
            self.cover_path_edit.clear()
        if hasattr(self, "btn_cover_upscale"):
            self.btn_cover_upscale.setEnabled(False)
        self._set_cover_status("")
        self._refresh_cover_preview_gui_rule()

    def _gui_rule_upscale_cover(self, force: bool = False) -> None:
        """把用户为 GUI规则导入的封面图做 AI 超分，结果替换本次封面。"""
        from . import cover_hd as _chd
        src = self._cover_path
        if not (src and os.path.isfile(src)):
            self._set_cover_status(tr("dlg.hd_need_import"))
            return
        if not _chd.supported():
            self._set_cover_status(tr("dlg.hd_unsupported"))
            return

        self._set_cover_status(tr("dlg.hd_enhancing"))
        worker = _UserCoverEnhanceWorker(
            src, target_long_edge=self._current_hd_target(), force=bool(force))
        old = getattr(self, "_gui_rule_cover_worker", None)
        if old is not None:
            for sig in (getattr(old, "done", None), getattr(old, "status", None),
                        getattr(old, "progress", None)):
                if sig is not None:
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):  # noqa: BLE001
                        pass
        self._gui_rule_cover_worker = worker
        # 完成标志：done 之后的进度信号不得再把「已完成」改回「正在清晰化」。
        state = {"done": False}

        def on_done(out: str, msg: str) -> None:
            state["done"] = True
            if out and os.path.isfile(out):
                self._cover_path = out
                if hasattr(self, "cover_path_edit"):
                    self.cover_path_edit.setText(out)
            self._set_cover_status(msg)
            self._refresh_cover_preview_gui_rule()
            if hasattr(self, "btn_cover_upscale"):
                self.btn_cover_upscale.setEnabled(True)

        def on_status(msg: str) -> None:
            if not state["done"]:
                self._set_cover_status(msg)

        def on_progress(pct: int) -> None:
            if not state["done"] and 0 <= pct < 100:
                self._set_cover_status(tr("dlg.hd_enhancing") + f" {pct}%")

        worker.done.connect(on_done)
        worker.status.connect(on_status)
        worker.progress.connect(on_progress)
        worker.start()

    def _show_local_cover(self, path: str) -> bool:
        """用本地图片填充头图卡；成功返回 True，失败保留首字占位。"""
        path = str(path or "")
        label = getattr(self, "_hero_cover", None)
        if not path or not os.path.isfile(path) or label is None:
            return False
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return False
        label.setText("")
        label.setPixmap(pixmap.scaled(
            44, 60, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        return True

    def _start_hero_cover(self, book: Dict[str, Any], title: str) -> None:
        """异步加载头图卡封面（与书卡封面通道一致）。

        GUI规则等本地 EPUB 直接传 ``initial_cover_path``，不再走网络；
        文库8 只给 id 没给 cover 时按 aid 走 App API 专用接口；
        其它书源走 book 带的 cover URL（cover_helper 智能入口）。
        """
        if self._show_local_cover(self._initial_cover_path):
            return
        cover_url = str(book.get("cover", "") or "")
        cover_aid = str(book.get("cover_aid", "") or "").strip()
        src = str(book.get("source", "") or "")
        if not cover_aid and not cover_url and src == "wenku8" \
                and str(book.get("id", "")).isdigit():
            cover_aid = str(book["id"])
        if not (cover_aid or cover_url):
            return
        try:
            loader = _HeroCoverLoader(cover_url, app_aid=cover_aid, title=title)
            loader.loaded.connect(self._on_hero_cover_loaded)
            # 同一份原始封面字节交给「封面清晰化」，避免二次联网取图。
            loader.cover_bytes.connect(self._on_hero_cover_bytes)
            loader.start()
            self._hero_cover_loader = loader
        except Exception:  # noqa: BLE001
            pass

    def _on_hero_cover_loaded(self, img: QImage) -> None:
        """封面到达：缩放填入头图位并清除首字文本。空图保持占位不变。"""
        if img.isNull():
            return
        label = getattr(self, "_hero_cover", None)
        if label is None:
            return
        pixmap = QPixmap.fromImage(img).scaled(
            44, 60, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if not pixmap.isNull():
            label.setText("")  # 去掉书名首字，改用真实封面
            label.setPixmap(pixmap)

    def _refresh_cover_preview(self) -> None:
        """按当前选中/已记住的封面路径刷新预览图。"""
        if self.official_cover_preview is None:
            return
        path = self.official_cover_path
        if path and os.path.isfile(path):
            pixmap = QPixmap(path)
            if not pixmap.isNull():
                scaled = pixmap.scaled(
                    self.official_cover_preview.width() - 8, 172,
                    Qt.KeepAspectRatio, Qt.SmoothTransformation)
                self.official_cover_preview.setPixmap(scaled)
                return
        self.official_cover_preview.setText(tr("dlg.official_cover_none"))

    def _pick_official_cover(self) -> None:
        """选择 App「保存」出来的本地封面图片（原图，不失真）。"""
        path, _ = QFileDialog.getOpenFileName(
            self, tr("dlg.official_pick_title"), "",
            "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp);;所有文件 (*.*)")
        if not path:
            return
        # 立即复制到覆盖表目录并持久化，保证关掉对话框也不丢
        bid = str(self.book.get("id", "") or "")
        from .fanqie_core.meta_override import save_cover_file, set_override
        saved = save_cover_file(bid, path)
        if not saved:
            # 保存失败：不要假装成功，否则用户以为选了、实际还是原图
            QMessageBox.warning(self, tr("common.tip"), tr("dlg.official_cover_fail"))
            return
        self.official_cover_path = saved
        title = self.official_title_edit.text().strip() if self.official_title_edit else ""
        set_override(bid, title=title, cover_path=saved)
        self._official_cleared = False
        if getattr(self, "fanqie_hd_btn", None) is not None:
            self.fanqie_hd_btn.setEnabled(True)
        if self.official_cover_label is not None:
            self.official_cover_label.setText(tr("dlg.official_cover_set"))
        self._refresh_cover_preview()

    def _clear_official(self) -> None:
        """清空官方信息修正输入，并标记删除持久化的覆盖表记录。"""
        if self.official_title_edit is not None:
            self.official_title_edit.clear()
        if self.official_cover_edit is not None:
            self.official_cover_edit.clear()
        self.official_cover_path = ""
        if self.official_cover_label is not None:
            self.official_cover_label.setText(tr("dlg.official_cover_none"))
        self._refresh_cover_preview()
        self._official_cleared = True

    # ---------- 封面清晰化 ----------
    def _set_hd_preview(self, path: str, fallback_text: str = "") -> None:
        """刷新封面预览；无有效图片时恢复文字占位（先清 pixmap 避免残留）。"""
        label = getattr(self, "hd_cover_preview", None)
        if label is None:
            return
        if path and os.path.isfile(path):
            pixmap = QPixmap(path)
            if not pixmap.isNull():
                scaled = pixmap.scaled(
                    max(80, label.width() - 8), 142,
                    Qt.KeepAspectRatio, Qt.SmoothTransformation)
                label.setText("")
                label.setPixmap(scaled)
                return
        label.setPixmap(QPixmap())
        label.setText(fallback_text or tr("dlg.hd_none_short"))

    def _hd_set_result(self, path: str, message: str = "") -> None:
        """统一处理清晰化结果：更新路径 + 预览 + 状态。"""
        if path and os.path.isfile(path):
            self.hd_cover_path = path
            self._set_hd_preview(path)
            if self.hd_status_label is not None:
                self.hd_status_label.setText(message or tr("dlg.hd_ok"))
        else:
            if self.hd_status_label is not None:
                self.hd_status_label.setText(message or tr("dlg.hd_fail"))

    def _on_hero_cover_bytes(self, data: bytes) -> None:
        """头图线程拿到本书封面原图：缓存下来供「一键清晰化」直接复用。

        这是本功能的核心——清晰化的对象是**本书自带封面**，不是用户导入图。
        """
        if not data:
            return
        from . import cover_hd as _chd
        if not _chd.is_image_data(data):
            return
        src = _chd.save_bytes_as_cover(
            data, f"book_{self.book.get('id', '')}")
        if not src:
            return
        self.hd_source_path = src
        self._hd_source_is_hd = _chd.is_hd_image(src)
        self._set_hd_preview(src)
        if self.hd_status_label is not None and not self.hd_cover_path:
            self.hd_status_label.setText(
                tr("dlg.hd_source_hd") if self._hd_source_is_hd
                else tr("dlg.hd_source_ready"))

    def _hd_enhance_current(self, force: bool = False) -> None:
        """一键清晰化本书自带封面；force=True 时绕过官方大图跳过逻辑。"""
        if self.hd_status_label is not None:
            self.hd_status_label.setText(tr("dlg.hd_enhancing"))
        if self.hd_progress is not None:
            self.hd_progress.setText("0%")
        worker = _BookCoverEnhanceWorker(
            self.book, self.hd_source_path,
            target_long_edge=self._current_hd_target(),
            force=bool(force))
        self._hd_start_worker(worker)

    def _hd_save_cover(self) -> None:
        """把本书封面**原图**另存为本地图片文件（未经 AI 清晰化）。

        只取原始封面：头图线程缓存的原图 > 现场取一次原图。
        刻意不使用 hd_cover_path（那是 AI 清晰化结果），也不改动下载用
        的封面路径——这是独立于「清晰化」和「EPUB 封面」的纯保存功能。
        """
        import shutil

        from . import cover_hd as _chd

        src = self.hd_source_path
        if not (src and os.path.isfile(src)):
            # 头图线程还没回来：现场取一次本书原图（失败则提示，不报错）
            data = _chd.book_cover_bytes(self.book)
            src = _chd.save_bytes_as_cover(
                data, f"book_{self.book.get('id', '')}")
        if not (src and os.path.isfile(src)):
            QMessageBox.information(
                self, tr("common.tip"), tr("dlg.hd_save_no_cover"))
            return

        ext = os.path.splitext(src)[1].lower() or ".jpg"
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
            ext = ".jpg"
        title = sanitize_filename(str(self.book.get("title", "") or "cover"))[:48] \
            or "cover"
        default_name = f"{title}_封面原图{ext}"
        default_dir = QStandardPaths.writableLocation(
            QStandardPaths.DownloadLocation) or os.path.expanduser("~")
        path, _ = QFileDialog.getSaveFileName(
            self, tr("dlg.hd_save_title"),
            os.path.join(default_dir, default_name),
            "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp);;所有文件 (*.*)")
        if not path:
            return
        try:
            shutil.copyfile(src, path)
            if self.hd_status_label is not None:
                self.hd_status_label.setText(
                    tr("dlg.hd_save_ok", path=os.path.basename(path)))
        except Exception:  # noqa: BLE001
            QMessageBox.warning(self, tr("common.tip"), tr("dlg.hd_save_fail"))

    def _hd_start_worker(self, worker) -> None:
        # 上一个线程对象由全局集合持有直到自然结束，这里只断开 UI 回连。
        old = getattr(self, "_hd_worker", None)
        if old is not None:
            for sig in (getattr(old, "done", None), getattr(old, "status", None),
                        getattr(old, "progress", None)):
                if sig is None:
                    continue
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):  # noqa: BLE001
                    pass
        self._hd_worker = worker
        worker.done.connect(self._hd_set_result)
        worker.status.connect(
            lambda s: self.hd_status_label.setText(s) if self.hd_status_label else None)
        worker.progress.connect(
            lambda p: self.hd_progress.setText(f"{p}%") if self.hd_progress else None)
        worker.start()

    def _add_hd_target_selector(self, layout, attr: str) -> QComboBox:
        """往高清化分组加「AI 超分输出档位」下拉框，三处分组共用。"""
        from . import cover_hd as _chd
        row = QHBoxLayout()
        row.addWidget(QLabel(tr("dlg.hd_target")))
        combo = QComboBox()
        combo.setObjectName(attr)
        for value, key in (
            (_chd.TARGET_4X, "dlg.hd_target_4x"),
            (_chd.TARGET_2K, "dlg.hd_target_2k"),
            (_chd.TARGET_4K, "dlg.hd_target_4k"),
        ):
            combo.addItem(tr(key), value)
        idx = combo.findData(_chd.configured_target())
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.setToolTip(tr("dlg.hd_target_tip"))
        combo.currentIndexChanged.connect(
            lambda _i, c=combo: self._on_hd_target_changed(c))
        row.addWidget(combo, 1)
        layout.addLayout(row)
        setattr(self, attr, combo)
        return combo

    def _add_hd_force_button(self, layout, attr: str, callback) -> QPushButton:
        """添加独立「强制 AI 清晰化」按钮；点它就绕过官方大图跳过逻辑。"""
        btn = QPushButton(tr("dlg.hd_force"))
        btn.setObjectName(attr)
        btn.setToolTip(tr("dlg.hd_force_tip"))
        btn.clicked.connect(callback)
        layout.addWidget(btn)
        setattr(self, attr, btn)
        return btn

    def _on_hd_target_changed(self, combo: QComboBox) -> None:
        """档位变化即持久化，并同步本弹窗内其它高清化分组的档位。"""
        from . import cover_hd as _chd
        try:
            value = int(combo.currentData() or 0)
        except (TypeError, ValueError):
            value = 0
        _chd.set_configured_target(value)
        for attr in ("hd_target_combo", "fanqie_hd_target_combo",
                     "qimao_hd_target_combo", "gui_rule_hd_target_combo"):
            other = getattr(self, attr, None)
            if other is None or other is combo:
                continue
            idx = other.findData(value)
            if idx >= 0 and other.currentIndex() != idx:
                other.blockSignals(True)
                other.setCurrentIndex(idx)
                other.blockSignals(False)

    def _current_hd_target(self) -> int:
        """本次清晰化使用的输出档位（长边像素，0 表示仅 4x）。"""
        for attr in ("fanqie_hd_target_combo", "qimao_hd_target_combo",
                     "gui_rule_hd_target_combo", "hd_target_combo"):
            combo = getattr(self, attr, None)
            if combo is not None:
                try:
                    return int(combo.currentData() or 0)
                except (TypeError, ValueError):
                    return 0
        return 0

    def _hd_toggle_more(self, checked: bool = False) -> None:
        """展开/收起次要方式（URL、识图、辅助按钮）。

        用按钮的 checked 状态而非 isVisible 判断：对话框尚未 show 时
        isVisible 恒为 False，会导致二次点击状态错乱。
        """
        widget = getattr(self, "_hd_more_widget", None)
        if widget is not None:
            widget.setVisible(bool(checked))

    def _hd_open_reverse(self) -> None:
        """在浏览器打开以图搜图引擎页，用户上传小封面找原图。"""
        from . import cover_hd as _chd
        engine = str(self.hd_engine_combo.currentData() or "saucenao")
        ok = _chd.open_reverse_engine(engine)
        if self.hd_status_label is not None:
            self.hd_status_label.setText(
                tr("dlg.hd_browser_ok") if ok else tr("dlg.hd_browser_fail"))

    def _hd_from_url(self) -> None:
        url = self.hd_url_edit.text().strip() if self.hd_url_edit else ""
        if not url.startswith(("http://", "https://")):
            if self.hd_status_label is not None:
                self.hd_status_label.setText(tr("dlg.hd_url_bad"))
            return
        w = _CoverHDWorker("url", url)
        self._hd_start_worker(w)

    def _hd_pick_local(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, tr("dlg.hd_pick_title"), "",
            "图片文件 (*.jpg *.jpeg *.png *.webp *.bmp);;所有文件 (*.*)")
        if not path:
            return
        self._hd_set_result(path, tr("dlg.hd_ok"))

    def _hd_upscale(self) -> None:
        """对当前选中的高清图做 AI 超分；没选则提示先用其它方式取图。"""
        from . import cover_hd as _chd
        src = self.hd_cover_path
        if not src or not os.path.isfile(src):
            if self.hd_status_label is not None:
                self.hd_status_label.setText(tr("dlg.hd_need_src"))
            return
        if not _chd.supported():
            if self.hd_status_label is not None:
                self.hd_status_label.setText(tr("dlg.hd_unsupported"))
            return
        w = _CoverHDWorker("upscale", src,
                           target_long_edge=self._current_hd_target())
        self._hd_start_worker(w)

    # ---------- 番茄：对用户导入的图做 AI 清晰化 ----------
    def _fanqie_set_status(self, text: str, show: bool = True) -> None:
        lbl = getattr(self, "fanqie_hd_status", None)
        if lbl is not None:
            lbl.setText(text)
            lbl.setVisible(bool(show and text))

    def _fanqie_upscale_imported(self, force: bool = False) -> None:
        """把**用户自己导入的那张封面图**做 AI 超分，结果替换本次封面。

        这是番茄的诉求：封面由用户导入，清晰化的对象就是这一张，不去联网
        另找图。超分完成后写回覆盖表（持久化），下次打开弹窗仍是清晰版。
        """
        from . import cover_hd as _chd
        src = self.official_cover_path
        if not (src and os.path.isfile(src)):
            self._fanqie_set_status(tr("dlg.hd_need_import"))
            return
        if not _chd.supported():
            self._fanqie_set_status(tr("dlg.hd_unsupported"))
            return
        self._fanqie_set_status(tr("dlg.hd_enhancing"))
        worker = _UserCoverEnhanceWorker(
            src, target_long_edge=self._current_hd_target(),
            force=bool(force))
        old = getattr(self, "_fanqie_hd_worker", None)
        if old is not None:
            for sig in (getattr(old, "done", None), getattr(old, "status", None),
                        getattr(old, "progress", None)):
                if sig is not None:
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):  # noqa: BLE001
                        pass
        self._fanqie_hd_worker = worker
        # 进度与完成文案共用同一个状态标签：worker 在 done 之后还会在 finally
        # 补发一次 progress(100)，若照单全收会把刚写好的「已完成」覆盖成
        # 「正在清晰化 100%」，永远停在进行中。这里加完成标志位 + 忽略 100%，
        # 保证 done 之后的进度信号不再改写结果文案。
        state = {"done": False}

        def _on_progress(p: int) -> None:
            if state["done"] or p >= 100:
                return
            self._fanqie_set_status(f"{tr('dlg.hd_enhancing')} {p}%")

        def _on_done(path: str, message: str) -> None:
            state["done"] = True
            self._on_fanqie_hd_done(path, message)

        worker.status.connect(lambda s: self._fanqie_set_status(s))
        worker.progress.connect(_on_progress)
        worker.done.connect(_on_done)
        worker.start()

    def _on_fanqie_hd_done(self, path: str, message: str) -> None:
        """超分完成：写回覆盖表并刷新预览。失败时 path 是原图，照常保留。"""
        if not (path and os.path.isfile(path)):
            self._fanqie_set_status(message or tr("dlg.hd_fail"))
            return
        bid = str(self.book.get("id", "") or "")
        try:
            from .fanqie_core.meta_override import save_cover_file, set_override
            saved = save_cover_file(bid, path)
            if saved:
                self.official_cover_path = saved
                title = (self.official_title_edit.text().strip()
                         if self.official_title_edit else "")
                set_override(bid, title=title, cover_path=saved)
        except Exception:  # noqa: BLE001 - 落盘失败也不影响本次使用
            pass
        self._refresh_cover_preview()
        self._fanqie_set_status(message)

    # ---------- 七猫：直接用本书原封面做 AI 超分 ----------
    def _qimao_set_status(self, text: str, progress: str = "") -> None:
        lbl = getattr(self, "qimao_hd_status", None)
        if lbl is not None:
            lbl.setText(text)
        pl = getattr(self, "qimao_hd_progress", None)
        if pl is not None:
            pl.setText(progress)

    def _qimao_set_preview(self, path: str) -> None:
        label = getattr(self, "qimao_hd_preview", None)
        if label is None:
            return
        if path and os.path.isfile(path):
            pixmap = QPixmap(path)
            if not pixmap.isNull():
                label.setText("")
                label.setPixmap(pixmap.scaled(
                    max(80, label.width() - 8), 142,
                    Qt.KeepAspectRatio, Qt.SmoothTransformation))
                return
        label.setPixmap(QPixmap())
        label.setText(tr("dlg.hd_none_short"))

    def _qimao_hd_enhance_book(self, force: bool = False) -> None:
        """一键清晰化本书原封面（七猫不需要用户导入任何图片）。"""
        self._qimao_set_status(tr("dlg.hd_enhancing"), "0%")
        worker = _BookCoverFetchEnhanceWorker(
            self.book, target_long_edge=self._current_hd_target(),
            force=bool(force))
        old = getattr(self, "_qimao_hd_worker", None)
        if old is not None:
            for sig in (getattr(old, "done", None), getattr(old, "status", None),
                        getattr(old, "progress", None)):
                if sig is not None:
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError):  # noqa: BLE001
                        pass
        self._qimao_hd_worker = worker
        # 同番茄：进度与完成文案共用状态标签，done 之后 worker 还会补发
        # progress(100)。加完成标志位 + 忽略 100%，避免结果被改回「正在清晰化」。
        state = {"done": False}

        def _on_progress(p: int) -> None:
            if state["done"] or p >= 100:
                return
            self._qimao_set_status(tr("dlg.hd_enhancing"), f"{p}%")

        def _on_done(path: str, message: str) -> None:
            state["done"] = True
            self._on_qimao_hd_done(path, message)

        worker.status.connect(lambda s: self._qimao_set_status(s))
        worker.progress.connect(_on_progress)
        worker.done.connect(_on_done)
        worker.start()

    def _on_qimao_hd_done(self, path: str, message: str) -> None:
        self.qimao_hd_path = path if (path and os.path.isfile(path)) else ""
        if path:
            self._qimao_set_preview(path)
        self._qimao_set_status(message, "")

    def _qimao_hd_clear(self) -> None:
        """清除清晰化结果，回到七猫默认封面。"""
        self.qimao_hd_path = ""
        self._qimao_set_preview("")
        self._qimao_set_status(tr("dlg.qimao_hd_none"), "")

    def _hd_clear(self) -> None:
        """清除清晰化结果，回到本书默认封面；原图仍保留可供再次清晰化。"""
        self.hd_cover_path = ""
        self._set_hd_preview(self.hd_source_path, tr("dlg.hd_none_short"))
        if self.hd_status_label is not None:
            self.hd_status_label.setText(tr("dlg.hd_none"))
        if self.hd_url_edit is not None:
            self.hd_url_edit.clear()
        if self.hd_progress is not None:
            self.hd_progress.setText("")

    def _sync_epub_group_visibility(self) -> None:
        """EPUB 排版分组只在 EPUB 格式下显示。"""
        grp = getattr(self, "_epub_group", None)
        if grp is None:
            return
        grp.setVisible(self.fmt_combo.currentText() == "epub")

    # ---------- 预览与输出 ----------
    def _update_preview(self) -> None:
        start = self.start_spin.value() if self.range_check.isChecked() else 0
        end = self.end_spin.value() if self.range_check.isChecked() else 0
        name = render_filename(
            self.template_edit.text(), self.book.get("title", ""),
            author=self.book.get("author", ""),
            book_id=str(self.book.get("id", "")),
            fmt=self.fmt_combo.currentText(),
            start=start, end=end,
        )
        ext = self.fmt_combo.currentText()
        if ext == "chapter":
            self.preview.setText(tr("dlg.preview_dir", name=name))
        else:
            self.preview.setText(tr("dlg.preview_file", name=name, ext=ext))

    def options(self) -> Dict[str, Any]:
        """返回本次下载的全部选项；EPUB 排版参数会透传给内核。"""
        scoped = self.range_check.isChecked()
        vol = str(self.dlg_volume_font.currentData() or "__auto__")
        opts: Dict[str, Any] = {
            "start_chapter": self.start_spin.value() if scoped else 0,
            "end_chapter": self.end_spin.value() if scoped else 0,
            "filename_template": self.template_edit.text().strip(),
            # 以下仅 EPUB 生效；非 EPUB 格式下载核心会忽略这些参数
            "chapter_font": str(self.dlg_chapter_font.currentData() or ""),
            "volume_font": "" if vol == "__auto__" else vol,
            "chapter_color": self.dlg_chapter_color,
            "volume_color": self.dlg_volume_color,
            "colorize_dialogue": self.colorize_check.isChecked(),
            "smart_art": self.smart_art_check.isChecked(),
            "chapter_hero": self.hero_check.isChecked(),
            "hero_mode": str(self.hero_mode_combo.currentData() or "rotate"),
            "hero_fixed": str(self.hero_fixed_combo.currentData() or ""),
            "chapter_tail": self.tail_check.isChecked(),
            "tail_mode": str(self.tail_mode_combo.currentData() or "rotate"),
            "tail_fixed": str(self.tail_fixed_combo.currentData() or ""),
        }
        # GUI规则专用：本次重建用指定图片替换 EPUB 封面（留空则沿用原书封面）
        if getattr(self, "_cover_path", ""):
            opts["cover_path"] = self._cover_path
        # 文库8分卷导出（仅文库8面板存在时才写入；其他书源 options 完全不变）
        if getattr(self, "_volume_group", None) is not None:
            from gui.wenku8_core.wenku8_volumes import (
                MODE_WHOLE, MODE_PER_VOLUME, MODE_SELECTED,
            )
            if self._vol_radio_selected.isChecked():
                opts["volume_mode"] = MODE_SELECTED
                opts["selected_volumes"] = self._selected_volume_names()
            elif self._vol_radio_per.isChecked():
                opts["volume_mode"] = MODE_PER_VOLUME
                opts["selected_volumes"] = []
            else:
                opts["volume_mode"] = MODE_WHOLE
                opts["selected_volumes"] = []

        # 封面高清化（本次下载临时指定高清封面，透传给文库8内核）
        if getattr(self, "_hd_group", None) is not None and self.hd_cover_path:
            opts["hd_cover_path"] = self.hd_cover_path

        # 七猫封面清晰化：直接用超分后的本书封面
        if getattr(self, "_qimao_hd_group", None) is not None and self.qimao_hd_path:
            opts["hd_cover_path"] = self.qimao_hd_path

        # 番茄官方信息修正（透传给内核写入覆盖表）
        if self._official_group is not None:
            opts["official_title"] = (self.official_title_edit.text().strip()
                                      if self.official_title_edit else "")
            opts["official_cover_url"] = (self.official_cover_edit.text().strip()
                                          if self.official_cover_edit else "")
            opts["official_cover_path"] = self.official_cover_path
            opts["official_clear"] = self._official_cleared
        return opts

    def format(self) -> str:
        return self.fmt_combo.currentText()
