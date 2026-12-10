"""
本地数据持久化：书架、任务队列、历史记录。

数据以 JSON 文件保存在用户目录 ``~/.qimao_gui/`` 下，读写带线程锁，
每次变更自动落盘。工具类方法均返回浅拷贝，避免外部修改内部状态。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from copy import deepcopy
from typing import Any, Dict, List, Optional

from .logutil import logger

#: 进程级设置文件锁。
#:
#: settings.json 的读写是「整文件读取 → 改一个键 → 整文件写回」。DataStore 允许
#: 多实例并存（主窗口一个、fanqie_core.meta_override 一个、测试一个），每实例
#: 各有一把 threading.RLock，两个实例同时写会互相覆盖：下载线程写
#: fanqie_meta_overrides 的同时主线程写 language，后写者会把前者刚写的键抹掉。
#: 这里用模块级锁把同进程内的设置读写串行化，成本可忽略、彻底消除该竞态。
_SETTINGS_LOCK = threading.RLock()

#: settings.json 的进程级读取缓存：path -> (mtime_ns, size, data)。
#:
#: settings_get() 在 UI 高频刷新路径上会被反复调用（每张队列卡片取主题色、
#: 阅读器取字体、页面取配色）。原实现每次都 open + json.load 整份文件，
#: 文件存在时实测约 10µs/次。这里用文件时间戳 + 大小做失效校验：
#: - 进程内所有 DataStore 实例共享同一份缓存，配合 _SETTINGS_LOCK 保证一致；
#: - 外部（用户或其他进程）改了文件，stat 签名变化会触发重新读取；
#: - settings_set() 写完盘后主动刷新缓存，读到的永远是最新值。
_SETTINGS_CACHE: Dict[str, tuple] = {}


def _now() -> str:
    """当前时间的可读字符串。"""
    return time.strftime("%Y-%m-%d %H:%M:%S")


class DataStore:
    """统一管理三类持久化数据。"""

    def __init__(self, base_dir: Optional[str] = None) -> None:
        self.base_dir = base_dir or os.path.join(os.path.expanduser("~"), ".qimao_gui")
        os.makedirs(self.base_dir, exist_ok=True)
        self.shelf_path = os.path.join(self.base_dir, "shelf.json")
        self.queue_path = os.path.join(self.base_dir, "queue.json")
        self.history_path = os.path.join(self.base_dir, "history.json")
        self.progress_path = os.path.join(self.base_dir, "progress.json")
        self.read_history_path = os.path.join(self.base_dir, "read_history.json")
        self.settings_path = os.path.join(self.base_dir, "settings.json")
        # --- 扩展数据（增量追更/排版预设/搜索历史/书签/追更记录）---
        self.presets_path = os.path.join(self.base_dir, "epub_presets.json")
        self.search_history_path = os.path.join(self.base_dir, "search_history.json")
        self.bookmarks_path = os.path.join(self.base_dir, "bookmarks.json")
        self.follow_path = os.path.join(self.base_dir, "follow.json")
        self._lock = threading.RLock()

        self._shelf: List[Dict[str, Any]] = self._load(self.shelf_path, [])
        self._queue: List[Dict[str, Any]] = self._load(self.queue_path, [])
        self._history: List[Dict[str, Any]] = self._load(self.history_path, [])
        self._progress: List[Dict[str, Any]] = self._load(self.progress_path, [])
        self._read_history: List[Dict[str, Any]] = self._load(self.read_history_path, [])
        self._presets: List[Dict[str, Any]] = self._load(self.presets_path, [])
        self._search_history: List[Dict[str, Any]] = self._load(self.search_history_path, [])
        self._bookmarks: List[Dict[str, Any]] = self._load(self.bookmarks_path, [])
        self._follow: List[Dict[str, Any]] = self._load(self.follow_path, [])
        # 运行时任务状态不持久化（暂停/进度等），只持久化任务描述
        for t in self._queue:
            if t.get("status") in ("downloading", "waiting", "paused"):
                t["status"] = "interrupted"
                t["progress"] = 0
        # 进度数字字段来自磁盘，可能是旧版本/手工编辑留下的脏值。
        # 不归一的话，阅读器打开这本书时 ``int("abc")`` 直接抛异常，
        # 表现为「点书没反应」（静默打不开），见 tests/test_progress_sanitize.py。
        self._progress = [self._sanitize_progress(p) for p in self._progress
                          if isinstance(p, dict)]

    # ------------------------------------------------------------------ 通用

    @staticmethod
    def _quarantine(path: str, reason: str) -> None:
        """把读不动的数据文件改名隔离，**绝不就地覆盖**。

        历史缺陷（静默丢数据）：``_load`` 解析失败时只记一条 warning 就返回默认值，
        损坏文件原地不动。随后用户做任何一次操作（加一本新书 / 拖一下进度条）都会
        调 ``_save``，用「只含这一条新记录」的内存状态 os.replace 掉原文件——
        几百本书、上千条历史瞬间消失且无任何提示，与 ``_atomic_write`` 文档里
        「避免造成书架/历史永久丢失」的意图正好相反。

        这里把损坏文件重命名为 ``<name>.corrupt-<时间戳>``：
        - 本次运行用的是默认值，程序不会崩；
        - 原始字节仍留在磁盘上，用户/开发者可以事后手工抢救；
        - 改名后原路径不存在，后续 ``_save`` 写的是全新文件，不会踩坏证据。
        """
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = f"{path}.corrupt-{stamp}"
        n = 1
        while os.path.exists(target):
            target = f"{path}.corrupt-{stamp}-{n}"
            n += 1
        try:
            os.replace(path, target)
            logger.error(
                f"数据文件「{os.path.basename(path)}」{reason}，"
                f"已备份为 {os.path.basename(target)} 并使用默认值启动。"
                f"原文件未被覆盖，可手工修复后改回原名。",
                tag="datastore")
        except OSError as exc:
            # 连改名都失败（只读目录 / 无权限）：只能继续用默认值，但必须喊出来
            logger.error(
                f"数据文件「{os.path.basename(path)}」{reason}，且备份失败"
                f"（{exc}）；本次将以默认值运行，写入可能覆盖原文件。",
                tag="datastore")

    @classmethod
    def _load(cls, path: str, default: Any) -> Any:
        if not os.path.exists(path):
            return deepcopy(default)  # 首次运行，文件尚未创建，属正常
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            # 按默认值的类型校验：list 对 list，dict 对 dict
            if isinstance(default, dict) and isinstance(data, dict):
                return data
            if isinstance(default, list) and isinstance(data, list):
                return data
            # 类型不匹配：旧版本残留或损坏
            cls._quarantine(
                path, f"结构不符（期望 {type(default).__name__}，"
                      f"实际 {type(data).__name__}）")
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            cls._quarantine(path, f"无法解析（{exc}）")
        return deepcopy(default)

    @staticmethod
    def _atomic_write(path: str, data: Any) -> bool:
        """原子写入 JSON：先写同目录临时文件再 os.replace，避免写入中断导致文件损坏。

        直接 ``open(path, 'w')`` 在写入过程中若进程退出/断电，会留下半截 JSON，
        下次启动 _load 解析失败并用默认值覆盖，造成书架/历史永久丢失。
        同目录临时文件保证 replace 在同一文件系统内，是原子操作。
        """
        tmp = f"{path}.tmp.{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error(f"写入数据失败: {os.path.basename(path)}",
                         exc=exc, tag="datastore")
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            return False

    def _save(self, path: str, data: List[Dict[str, Any]]) -> bool:
        return self._atomic_write(path, data)

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:12]

    # ------------------------------------------------------------------ 书架

    def shelf_add(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """添加书籍到书架；若同一 book_id+format 已存在则更新。"""
        with self._lock:
            entry = dict(entry)
            entry.setdefault("id", self.new_id())
            entry.setdefault("added_at", _now())
            for i, existing in enumerate(self._shelf):
                if existing.get("book_id") == entry.get("book_id") and existing.get("format") == entry.get("format"):
                    entry["id"] = existing["id"]
                    entry["added_at"] = existing["added_at"]
                    self._shelf[i] = entry
                    self._save(self.shelf_path, self._shelf)
                    return deepcopy(entry)
            self._shelf.append(entry)
            self._save(self.shelf_path, self._shelf)
            return deepcopy(entry)

    def shelf_remove(self, entry_id: str) -> bool:
        with self._lock:
            before = len(self._shelf)
            self._shelf = [e for e in self._shelf if e.get("id") != entry_id]
            if len(self._shelf) != before:
                self._save(self.shelf_path, self._shelf)
                return True
            return False

    def shelf_update(self, entry_id: str, changes: Dict[str, Any]) -> bool:
        with self._lock:
            for e in self._shelf:
                if e.get("id") == entry_id:
                    e.update(changes)
                    self._save(self.shelf_path, self._shelf)
                    return True
            return False

    def shelf_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._shelf)

    # ------------------------------------------------------------------ 任务队列

    def queue_add(self, task: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            task = dict(task)
            task.setdefault("id", self.new_id())
            task.setdefault("created_at", _now())
            task.setdefault("status", "waiting")
            task.setdefault("progress", 0)
            self._queue.append(task)
            self._save(self.queue_path, self._queue)
            return deepcopy(task)

    def queue_update(self, task_id: str, changes: Dict[str, Any],
                     save: bool = True) -> bool:
        """更新任务字段。

        :param save: 是否立即写盘。高频进度刷新（progress / 逐卷明细）传
            False 只改内存，避免每次回调整文件写盘造成卡顿；任务状态变化
            （完成/失败/取消）必须传 True 落盘，保证重启后状态不丢。
        """
        with self._lock:
            for t in self._queue:
                if t.get("id") == task_id:
                    t.update(changes)
                    if save:
                        self._save(self.queue_path, self._queue)
                    return True
            return False

    def queue_remove(self, task_id: str) -> bool:
        with self._lock:
            before = len(self._queue)
            self._queue = [t for t in self._queue if t.get("id") != task_id]
            if len(self._queue) != before:
                self._save(self.queue_path, self._queue)
                return True
            return False

    def queue_clear_finished(self) -> int:
        """清除已完成/失败/取消的任务，返回清除数量。"""
        with self._lock:
            before = len(self._queue)
            self._queue = [t for t in self._queue if t.get("status") not in ("done", "failed", "cancelled")]
            removed = before - len(self._queue)
            if removed:
                self._save(self.queue_path, self._queue)
            return removed

    def queue_clear_unfinished(self) -> int:
        """清除未完成的任务（等待/下载中/暂停/中断），返回清除数量。

        与 queue_clear_finished 互补：后者清 done/failed/cancelled，
        本方法清其余状态。残留 .part 临时文件由下载内核的取消流程自行回收。
        """
        with self._lock:
            before = len(self._queue)
            self._queue = [
                t for t in self._queue
                if t.get("status") not in ("waiting", "downloading", "paused", "interrupted")
            ]
            removed = before - len(self._queue)
            if removed:
                self._save(self.queue_path, self._queue)
            return removed

    def queue_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._queue)

    def queue_statuses(self) -> List[Dict[str, str]]:
        """只取 id / status 的轻量快照，供高频调度器扫描。

        队列定时器每 300ms 触发一次，若复用 queue_all() 就得每秒深拷贝
        整份队列（含每本书的 book / options / extra）。调度器此时只关心
        「有几个在跑、有没有等待的」，没必要复制大对象。真正要启动任务时
        再按 id 调 queue_find() 取完整副本。
        """
        with self._lock:
            return [
                {"id": str(t.get("id", "")), "status": str(t.get("status", ""))}
                for t in self._queue
            ]

    def queue_volume_snapshot(self) -> List[Dict[str, Any]]:
        """只取底部卷面板需要的字段，避免为纯展示刷新深拷贝整份队列。"""
        with self._lock:
            out: List[Dict[str, Any]] = []
            for t in self._queue:
                try:
                    vps = list((t.get("extra") or {}).get("volumes_progress") or [])
                except Exception:  # noqa: BLE001
                    vps = []
                if not vps:
                    continue
                book = t.get("book") or {}
                out.append({
                    "book": {"title": str(book.get("title", "") or "")},
                    "extra": {"volumes_progress": vps},
                })
            return out

    def queue_find(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for t in self._queue:
                if t.get("id") == task_id:
                    return deepcopy(t)
            return None

    # ------------------------------------------------------------------ 历史记录

    def history_add(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            record = dict(record)
            record.setdefault("id", self.new_id())
            record.setdefault("time", _now())
            self._history.insert(0, record)  # 最新在前
            if len(self._history) > 1000:
                self._history = self._history[:1000]
            self._save(self.history_path, self._history)
            return deepcopy(record)

    def history_remove(self, record_id: str) -> bool:
        with self._lock:
            before = len(self._history)
            self._history = [h for h in self._history if h.get("id") != record_id]
            if len(self._history) != before:
                self._save(self.history_path, self._history)
                return True
            return False

    def history_clear(self) -> None:
        with self._lock:
            self._history = []
            self._save(self.history_path, self._history)

    def history_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._history)

    # ------------------------------------------------------------------ 阅读进度

    def progress_get(self, book_key: str) -> Optional[Dict[str, Any]]:
        """按书籍标识（book_id）读取阅读进度。"""
        with self._lock:
            for p in self._progress:
                if p.get("book_id") == book_key:
                    return deepcopy(p)
            return None

    @staticmethod
    def _as_int(value: Any, default: int = 0) -> int:
        """把磁盘/调用方给的任意值安全转成 int。

        阅读进度的数字字段是**外部可写**的：旧版本可能写成字符串、用户可能
        手工改过 progress.json、同步/合并工具可能塞进 float 或 None。
        这些值原样进了 UI 后，``int(prog.get("chapter_index", 0))`` 会抛
        ValueError，导致「点这本书打不开，也没有任何提示」。这里统一兜底。
        """
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if value == value else default  # 排除 NaN
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    @classmethod
    def _sanitize_progress(cls, rec: Dict[str, Any]) -> Dict[str, Any]:
        """把一条进度记录的数值字段归一到合法范围（就地修改并返回）。"""
        rec["chapter_index"] = max(0, cls._as_int(rec.get("chapter_index"), 0))
        rec["scroll"] = max(0, cls._as_int(rec.get("scroll"), 0))
        pct = rec.get("percent", 0.0)
        try:
            pct = float(pct)
        except (TypeError, ValueError):
            pct = 0.0
        if pct != pct or pct in (float("inf"), float("-inf")):
            pct = 0.0
        rec["percent"] = min(100.0, max(0.0, pct))
        return rec

    def progress_save(self, book_key: str, chapter_index: int, scroll: int = 0,
                      percent: float = 0.0, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """保存/更新阅读进度。"""
        with self._lock:
            rec: Dict[str, Any] = {
                "book_id": book_key,
                "chapter_index": chapter_index,
                "scroll": scroll,
                "percent": percent,
                "updated_at": _now(),
            }
            if extra:
                rec.update(extra)
            self._sanitize_progress(rec)
            for i, p in enumerate(self._progress):
                if p.get("book_id") == book_key:
                    rec["id"] = p.get("id", self.new_id())
                    self._progress[i] = rec
                    self._save(self.progress_path, self._progress)
                    return deepcopy(rec)
            rec["id"] = self.new_id()
            self._progress.append(rec)
            self._save(self.progress_path, self._progress)
            return deepcopy(rec)

    def progress_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._progress)

    # ------------------------------------------------------------------ 阅读历史

    def read_history_add(self, record: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            record = dict(record)
            record.setdefault("id", self.new_id())
            record.setdefault("time", _now())
            self._read_history.insert(0, record)
            if len(self._read_history) > 1000:
                self._read_history = self._read_history[:1000]
            self._save(self.read_history_path, self._read_history)
            return deepcopy(record)

    def read_history_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._read_history)

    def read_history_clear(self) -> None:
        with self._lock:
            self._read_history = []
            self._save(self.read_history_path, self._read_history)

    # ------------------------------------------------------------------ 设置

    def _settings_data(self) -> Dict[str, Any]:
        """读取整份设置（带进程级缓存 + 文件变更校验），调用方须持有 _SETTINGS_LOCK。"""
        path = self.settings_path
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        cached = _SETTINGS_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            return cached[1]  # type: ignore[return-value]
        data = self._load(path, {})
        if not isinstance(data, dict):
            data = {}
        _SETTINGS_CACHE[path] = (sig, data)
        return data

    @staticmethod
    def _settings_sig(path: str) -> tuple | None:
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def settings_get(self, key: str, default: Any = None) -> Any:
        with _SETTINGS_LOCK:
            value = self._settings_data().get(key, default)
            # 缓存里的对象必须视为只读：fanqie meta_override / account 等调用方
            # 会拿到 dict 直接 pop / 赋值。加缓存前每次 _load 都返回新对象，
            # 现在必须显式复制，否则调用方改内存不改磁盘，重启后值又变回去。
            if isinstance(value, (dict, list)):
                return deepcopy(value)
            return value

    def settings_set(self, key: str, value: Any) -> None:
        with _SETTINGS_LOCK:
            data = dict(self._settings_data())
            # 同样防止调用方写完 settings_set 后又改手里的可变对象污染缓存
            data[key] = deepcopy(value) if isinstance(value, (dict, list)) else value
            self._atomic_write(self.settings_path, data)
            # 落盘后文件签名已变，主动同步缓存，避免下一次 get 再读一遍磁盘
            _SETTINGS_CACHE[self.settings_path] = (
                self._settings_sig(self.settings_path), data)

    def files(self) -> List[str]:
        """返回所有持久化文件名（供备份/恢复使用）。"""
        return [
            os.path.basename(self.shelf_path),
            os.path.basename(self.queue_path),
            os.path.basename(self.history_path),
            os.path.basename(self.progress_path),
            os.path.basename(self.read_history_path),
            os.path.basename(self.settings_path),
            os.path.basename(self.presets_path),
            os.path.basename(self.search_history_path),
            os.path.basename(self.bookmarks_path),
            os.path.basename(self.follow_path),
        ]

    # ------------------------------------------------------------ EPUB 排版预设

    def preset_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._presets)

    def preset_save(self, preset: Dict[str, Any]) -> Dict[str, Any]:
        """保存预设（按 name 覆盖）。"""
        with self._lock:
            preset = dict(preset)
            preset.setdefault("id", self.new_id())
            preset.setdefault("updated_at", _now())
            name = str(preset.get("name", "")).strip() or "未命名方案"
            preset["name"] = name
            for i, p in enumerate(self._presets):
                if p.get("name") == name:
                    preset["id"] = p.get("id", preset["id"])
                    self._presets[i] = preset
                    self._save(self.presets_path, self._presets)
                    return deepcopy(preset)
            self._presets.append(preset)
            self._save(self.presets_path, self._presets)
            return deepcopy(preset)

    def preset_remove(self, preset_id: str) -> bool:
        with self._lock:
            before = len(self._presets)
            self._presets = [p for p in self._presets if p.get("id") != preset_id]
            if len(self._presets) != before:
                self._save(self.presets_path, self._presets)
                return True
            return False

    # ------------------------------------------------------------ 搜索历史

    def search_history_all(self, limit: int = 30) -> List[str]:
        with self._lock:
            return [str(h.get("keyword", "")) for h in self._search_history[:limit]
                    if h.get("keyword")]

    def search_history_add(self, keyword: str) -> None:
        keyword = str(keyword or "").strip()
        if not keyword:
            return
        with self._lock:
            self._search_history = [h for h in self._search_history
                                    if h.get("keyword") != keyword]
            self._search_history.insert(0, {"keyword": keyword, "time": _now()})
            if len(self._search_history) > 100:
                self._search_history = self._search_history[:100]
            self._save(self.search_history_path, self._search_history)

    def search_history_clear(self) -> None:
        with self._lock:
            self._search_history = []
            self._save(self.search_history_path, self._search_history)

    # ------------------------------------------------------------ 书签

    def bookmark_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._bookmarks)

    def bookmark_add(self, book: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            bid = str(book.get("id", ""))
            for b in self._bookmarks:
                if b.get("id") == bid:
                    return deepcopy(b)
            rec = {
                "id": bid,
                "title": book.get("title", ""),
                "author": book.get("author", ""),
                "cover": book.get("cover", ""),
                # 书源随书签落库：点击书签加载详情时按源选内核，避免番茄书误判为七猫
                "source": book.get("source", ""),
                "added_at": _now(),
            }
            self._bookmarks.insert(0, rec)
            self._save(self.bookmarks_path, self._bookmarks)
            return deepcopy(rec)

    def bookmark_remove(self, book_id: str) -> bool:
        with self._lock:
            before = len(self._bookmarks)
            self._bookmarks = [b for b in self._bookmarks if b.get("id") != book_id]
            if len(self._bookmarks) != before:
                self._save(self.bookmarks_path, self._bookmarks)
                return True
            return False

    def bookmark_has(self, book_id: str) -> bool:
        with self._lock:
            return any(b.get("id") == book_id for b in self._bookmarks)

    # ------------------------------------------------------------ 追更记录

    def follow_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return deepcopy(self._follow)

    def follow_upsert(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """记录/更新某本书的追更状态：last_chapter / file_path / format。"""
        with self._lock:
            rec = dict(rec)
            bid = str(rec.get("book_id", ""))
            rec.setdefault("updated_at", _now())
            for i, f in enumerate(self._follow):
                if f.get("book_id") == bid and f.get("format") == rec.get("format"):
                    rec["id"] = f.get("id", self.new_id())
                    self._follow[i] = rec
                    self._save(self.follow_path, self._follow)
                    return deepcopy(rec)
            rec["id"] = self.new_id()
            self._follow.append(rec)
            self._save(self.follow_path, self._follow)
            return deepcopy(rec)

    def follow_remove(self, follow_id: str) -> bool:
        with self._lock:
            before = len(self._follow)
            self._follow = [f for f in self._follow if f.get("id") != follow_id]
            if len(self._follow) != before:
                self._save(self.follow_path, self._follow)
                return True
            return False

    # ------------------------------------------------------------------ 统计

    def stats(self) -> Dict[str, int]:
        with self._lock:
            successes = sum(1 for h in self._history if h.get("success"))
            return {
                "shelf": len(self._shelf),
                "queue_active": sum(1 for t in self._queue if t.get("status") in ("waiting", "downloading", "paused")),
                "history": len(self._history),
                "history_success": successes,
                "history_failed": len(self._history) - successes,
                "reading": len(self._progress),
                "read_history": len(self._read_history),
                "bookmarks": len(self._bookmarks),
                "presets": len(self._presets),
                "follow": len(self._follow),
            }
