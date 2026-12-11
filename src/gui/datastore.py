"""
本地数据持久化：书架、任务队列、历史记录。

数据以 JSON 文件保存在用户目录 ``~/.qimao_gui/`` 下，读写带线程锁，
每次变更自动落盘。工具类方法均返回浅拷贝，避免外部修改内部状态。
"""

from __future__ import annotations

import hashlib
import json
import math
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

#: settings.json 的进程级读取缓存：path -> (sig, data)，sig 含内容哈希。
#:
#: settings_get() 在 UI 高频刷新路径上会被反复调用（每张队列卡片取主题色、
#: 阅读器取字体、页面取配色）。原实现每次都 open + json.load 整份文件，
#: 文件存在时实测约 10µs/次。这里用签名做失效校验：
#: - 进程内所有 DataStore 实例共享同一份缓存，配合 _SETTINGS_LOCK 保证一致；
#: - 外部（用户或其他进程）改了文件，签名变化会触发重新读取；
#: - settings_set() 写完盘后主动刷新缓存，读到的永远是最新值。
#:
#: 历史缺陷（读到陈旧设置）：签名曾只用 (st_mtime_ns, st_size)。mtime 粒度粗的
#: 文件系统（FAT/exFAT、SMB/NFS 网络盘、部分容器 overlayfs）同一秒内的两次写入
#: mtime 相同；同步网盘（坚果云/Dropbox）也会在恢复文件时还原时间戳。此时
#: 「外部改了设置」对缓存不可见，settings_get 继续返回旧值——用户表现为
#: 「设置改了不生效，重启才好」。签名改为附带文件内容哈希后彻底消除该盲区。
_SETTINGS_CACHE: Dict[str, tuple] = {}

#: 按数据目录分组的进程级写锁：base_dir -> RLock。
#:
#: 历史缺陷（静默丢数据）：``self._lock`` 是**实例级**的，但进程内同时存在多个
#: DataStore 指向同一个 ``~/.qimaoo_gui``：主窗口一个、``fanqie_core.meta_override``
#: 一个模块级单例、``wenku8_auth`` 一个模块级单例，另有大量 ``DataStore()`` 临时实例。
#: 每个实例在构造时把 shelf/queue/history 读进自己的内存列表，此后所有写操作都是
#: 「改自己内存里的列表 → 整文件 os.replace」。后写者会把先写者刚写入的记录整体抹掉。
#: 实测：A、B 两实例，B 加书《Y》，A 再加书《Z》→ 磁盘只剩 X、Z，《Y》永久消失。
#: 这里把锁提升到进程级并按目录分组，保证同一份文件的「读-改-写」互斥。
_DIR_LOCKS: Dict[str, threading.RLock] = {}
_DIR_LOCKS_GUARD = threading.Lock()

#: 已删除条目的墓碑：file_path -> {被删除的 id}。
#:
#: 没有墓碑时的多实例删除会「复活」：A 删掉书架里的《Y》，B 的内存里还留着 Y，
#: B 下次做任何写入（加一本书、改标签）都会把 Y 连同一整份内存写回磁盘。
#: 墓碑记在本进程的内存里，所有实例共享；进程退出后墓碑消失，但由于删除动作
#: 本身已经把记录从磁盘抹掉，重启后不会再出现，语义是安全的。
_TOMBSTONES: Dict[str, set] = {}

#: 已被整体清空的数据文件：path 集合。
#:
#: 清空（"清空历史"/"清空队列"）发生时，本实例内存里未必包含了别的实例刚追加的
#: 记录，逐条记墓碑会漏。整文件墓碑让下一次合并把该文件所有历史条目全部丢弃，
#: 只保留清空之后新写入的内容。
_CLEARED_FILES: set = set()

#: 活着的 DataStore 实例：base_dir(abspath) -> [实例, ...]（弱引用，避免泄漏）。
#: 用于「一处清空、处处清空」——把某个数据文件清空时同步清掉同目录所有实例的
#: 内存副本，否则它们下次写入会把刚被清掉的记录带回来。
_INSTANCES: Dict[str, list] = {}
_INSTANCES_GUARD = threading.Lock()


def _dir_lock(base_dir: str) -> threading.RLock:
    """取（或创建）某个数据目录对应的进程级写锁。"""
    key = os.path.abspath(base_dir)
    with _DIR_LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DIR_LOCKS[key] = lock
        return lock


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
        self._lock = _dir_lock(self.base_dir)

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

        # 列表属性 ↔ 文件路径，供「一处清空、处处清空」同步内存用
        self._LIST_PATHS = {
            "_shelf": self.shelf_path,
            "_queue": self.queue_path,
            "_history": self.history_path,
            "_read_history": self.read_history_path,
            "_presets": self.presets_path,
            "_search_history": self.search_history_path,
            "_bookmarks": self.bookmarks_path,
            "_follow": self.follow_path,
        }
        with _INSTANCES_GUARD:
            _INSTANCES.setdefault(os.path.abspath(self.base_dir), []).append(self)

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

        历史缺陷（静默数据损坏）：临时文件名曾只用 ``os.getpid()``，同一进程内
        多个线程同时写同一个文件时会**共用同一个 tmp 路径**——两个文件句柄各自
        维护写偏移，交错覆盖，最后 replace 出来的 JSON 半截 A 半截 B，解析报
        ``JSONDecodeError``；后到的线程还会因为 tmp 已被 replace 而写入失败。
        实测 8 线程并发写同一文件，8/8 全部失败且文件内容损坏。
        改用 ``uuid4().hex`` 保证每次写的临时文件绝不相同。
        """
        tmp = f"{path}.tmp.{os.getpid()}.{uuid.uuid4().hex[:12]}"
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

    #: 各数据文件用于判定「同一条记录」的字段。用于多实例合并时对齐身份。
    _KEY_FIELDS = {
        "shelf.json": "id",
        "queue.json": "id",
        "history.json": "id",
        "progress.json": "book_key",
        "read_history.json": "id",
        "epub_presets.json": "id",
        "bookmarks.json": "book_id",
        "follow.json": "id",
    }

    def _save(self, path: str, data: List[Dict[str, Any]],
              merge: bool = True) -> bool:
        """写盘（默认写前把磁盘上本实例未知的记录并回来，防止多实例互相覆盖）。

        :param merge: 删除类操作必须传 False。原因：合并是「以内存为准、磁盘补漏」，
            刚从内存删掉的记录在磁盘上仍然存在，会被补回来。删除语义要求调用方
            先 ``_reload`` 与磁盘对齐，再 ``merge=False`` 整份写回。
        """
        if merge:
            key = self._KEY_FIELDS.get(os.path.basename(path), "id")
            merged = self._merge_disk(path, data, key)
            # 内存同步成合并后的结果，保证本实例后续读到别的实例新增的记录。
            # 必须用切片赋值原地改：调用方传进来的常常就是 self._shelf 本身。
            data[:] = merged
            # 顺带清掉本列表里那些「已在别处被删除」的条目（墓碑）
            dead = _TOMBSTONES.get(path, set())
            if dead:
                data[:] = [e for e in data
                           if not (isinstance(e, dict) and e.get(key) in dead)]
        return self._atomic_write(path, data)

    @staticmethod
    def _merge_disk(path: str, mem: List[Dict[str, Any]],
                    key: str = "id") -> List[Dict[str, Any]]:
        """写盘前把磁盘上「内存还不知道」的记录并回来，防止多实例互相覆盖。

        背景见 ``_DIR_LOCKS`` 的说明：进程内多个 DataStore 各持一份内存快照，
        直接整文件覆盖会让别人的新增记录永久消失。

        合并规则（以 ``mem`` 为准，磁盘仅补漏）：
        - ``mem`` 里存在的 id 用内存版本（本实例的修改优先）；
        - 只存在于磁盘的 id 追加到末尾（别的实例新增的，不能丢）；
        - 命中所属文件的墓碑集合的 id 一律丢弃（别的实例已删除）。

        删除语义由墓碑承担：本实例删掉的 id 记进 ``_TOMBSTONES``，
        此后任何实例再写该文件都会跳过这些 id，删掉的记录不会「复活」。
        """
        if path in _CLEARED_FILES:
            # 本文件已被清空：磁盘上残留的历史条目一律不补回来。
            # 各实例的内存已在 _mark_cleared 里同步清空，这里直接以内存为准。
            return mem
        disk = DataStore._load(path, [])
        if not isinstance(disk, list):
            return mem
        dead = _TOMBSTONES.get(path, set())
        mem_ids = {e.get(key) for e in mem
                   if isinstance(e, dict) and e.get(key)}
        merged = [e for e in mem
                  if not (isinstance(e, dict) and e.get(key) in dead)]
        for rec in disk:
            if not isinstance(rec, dict):
                continue
            rid = rec.get(key)
            if not rid or rid in mem_ids or rid in dead:
                continue
            merged.append(rec)
            mem_ids.add(rid)
        return merged

    @staticmethod
    def _mark_deleted(path: str, *ids: Any) -> None:
        """把某些 id 记为「已删除」，让后续任何实例的合并都不会把它们带回来。"""
        bucket = _TOMBSTONES.setdefault(path, set())
        for i in ids:
            if i:
                bucket.add(i)

    @staticmethod
    def _mark_cleared(path: str) -> None:
        """把整个文件标记为「已清空」，并**同步清空所有活着的实例的内存**。

        只记一个「文件已清空」的标记还不够：别的实例内存里仍留着清空之前的
        记录，它下一次写入就会把这些记录带回磁盘（实测「A 清空历史 → B 再加
        一条 → R1/R2 全部复活」）。所以这里顺手把同目录所有实例的对应列表
        一起清空，从根上消除「内存里还有幽灵记录」这个前提。
        """
        _CLEARED_FILES.add(path)
        with _INSTANCES_GUARD:
            peers = list(_INSTANCES.get(os.path.dirname(path), ()))
        for inst in peers:
            for attr, p in inst._LIST_PATHS.items():
                if p == path:
                    setattr(inst, attr, [])

    def _reload(self, attr: str, path: str) -> None:
        """从磁盘重新载入某个列表属性（调用方须持有 ``self._lock``）。"""
        data = self._load(path, [])
        if not isinstance(data, list):
            data = []
        if path in _CLEARED_FILES:
            setattr(self, attr, [])
            return
        dead = _TOMBSTONES.get(path, set())
        key = self._KEY_FIELDS.get(os.path.basename(path), "id")
        setattr(self, attr, [e for e in data
                             if isinstance(e, dict) and e.get(key) not in dead])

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
                # 去重以 book_id 为主身份：旧数据/批量导入的书可能缺字段，
                # 此时 None == None 会把完全不同的书误判成同一本（静默丢书）。
                # 要求 book_id 真实存在且相等；format 保持原比较（同 book_id
                # 且都无 format 的旧记录仍算同一本，符合既有语义）。
                e_bid, x_bid = entry.get("book_id"), existing.get("book_id")
                same_identity = (
                    e_bid is not None and x_bid is not None and e_bid == x_bid
                    and entry.get("format") == existing.get("format")
                )
                if same_identity:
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
            # 先与磁盘对齐：否则本实例内存里没有、但磁盘上有的记录会被 _save 合并回来
            self._reload("_shelf", self.shelf_path)
            before = len(self._shelf)
            self._shelf = [e for e in self._shelf if e.get("id") != entry_id]
            if len(self._shelf) != before:
                self._mark_deleted(self.shelf_path, entry_id)
                self._save(self.shelf_path, self._shelf, merge=False)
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
            self._reload("_queue", self.queue_path)
            before = len(self._queue)
            self._queue = [t for t in self._queue if t.get("id") != task_id]
            if len(self._queue) != before:
                self._mark_deleted(self.queue_path, task_id)
                self._save(self.queue_path, self._queue, merge=False)
                return True
            return False

    def queue_clear_finished(self) -> int:
        """清除已完成/失败/取消的任务，返回清除数量。"""
        with self._lock:
            self._reload("_queue", self.queue_path)
            before = len(self._queue)
            self._queue = [t for t in self._queue if t.get("status") not in ("done", "failed", "cancelled")]
            removed = before - len(self._queue)
            if removed:
                self._mark_cleared(self.queue_path)
                self._save(self.queue_path, self._queue, merge=False)
            return removed

    def queue_clear_unfinished(self) -> int:
        """清除未完成的任务（等待/下载中/暂停/中断），返回清除数量。

        与 queue_clear_finished 互补：后者清 done/failed/cancelled，
        本方法清其余状态。残留 .part 临时文件由下载内核的取消流程自行回收。
        """
        with self._lock:
            self._reload("_queue", self.queue_path)
            before = len(self._queue)
            self._queue = [
                t for t in self._queue
                if t.get("status") not in ("waiting", "downloading", "paused", "interrupted")
            ]
            removed = before - len(self._queue)
            if removed:
                self._mark_cleared(self.queue_path)
                self._save(self.queue_path, self._queue, merge=False)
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
            self._reload("_history", self.history_path)
            before = len(self._history)
            self._history = [h for h in self._history if h.get("id") != record_id]
            if len(self._history) != before:
                self._mark_deleted(self.history_path, record_id)
                self._save(self.history_path, self._history, merge=False)
                return True
            return False

    def history_clear(self) -> None:
        with self._lock:
            self._reload("_history", self.history_path)
            self._history = []
            self._mark_cleared(self.history_path)
            self._save(self.history_path, self._history, merge=False)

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

    def progress_map(self) -> Dict[str, Dict[str, Any]]:
        """一次性返回 ``{book_id: 进度副本}``，供整表渲染避免 O(n×m) 扫描。

        历史缺陷（书架页「未响应」）：``ShelfView._apply_filter`` 每渲染一行都调
        ``progress_get(key)``，而后者对整份 progress 列表做线性扫描 + deepcopy。
        1000 本书 × 1000 条进度 = 100 万次字符串比较，加上每次 deepcopy，
        切回书架/搜索筛选时主线程阻塞数秒，Windows 标题栏出现「未响应」。
        这里一次 O(m) 建索引，调用方每行 O(1) 取用，整体降到 O(n+m)。
        """
        with self._lock:
            return {str(p.get("book_id")): deepcopy(p)
                    for p in self._progress if p.get("book_id") is not None}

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
            # NaN 与 ±Inf 都不是合法章节号：int(inf) 会抛 OverflowError，
            # 曾导致外部手改 progress.json 塞入 Infinity 后「保存进度直接崩溃」。
            return int(value) if math.isfinite(value) else default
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
            self._reload("_read_history", self.read_history_path)
            self._read_history = []
            self._mark_cleared(self.read_history_path)
            self._save(self.read_history_path, self._read_history, merge=False)

    # ------------------------------------------------------------------ 设置

    def _settings_data(self) -> Dict[str, Any]:
        """读取整份设置（带进程级缓存 + 文件变更校验），调用方须持有 _SETTINGS_LOCK。"""
        path = self.settings_path
        sig = self._settings_sig(path)
        cached = _SETTINGS_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            return cached[1]  # type: ignore[return-value]
        data = self._load(path, {})
        if not isinstance(data, dict):
            data = {}
        # 用**本次判定用的 sig** 记账，不要重算。重算会命中 2 秒复核窗口里的旧签名，
        # 把「刚读到的新数据」配上一个「旧签名」写进缓存，下一次 get 就永远不失效。
        _SETTINGS_CACHE[path] = (sig, data)
        return data

    @staticmethod
    def _settings_sig(path: str) -> tuple | None:
        """缓存签名：stat 元信息 + 文件内容哈希。

        为什么要哈希：mtime/size 在粗粒度文件系统与网络同步盘上不足以区分两次
        写入（详见 ``_SETTINGS_CACHE`` 的说明）。

        为什么不做「元信息未变就跳过哈希」的优化：实测纯 stat 1.2µs、
        open+read+hash 10µs、json.load 16µs。靠时间窗口省下那 8µs，代价是
        「同秒内的外部改写」在窗口期内读不到——用户感受到的是「设置改了不生效」，
        而不是「快了 8 微秒」。设置文件通常 < 4KB，直接每次算哈希，
        缓存命中路径仍有 3 倍加速且**永远读到最新值**。
        """
        try:
            st = os.stat(path)
        except OSError:
            return None
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size,
                hashlib.blake2b(raw, digest_size=12).digest())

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
            # 写盘前先做严格 JSON 预检：set/bytes/自定义对象不可序列化，
            # NaN/Inf 会被写成非标准 JSON（NaN/Infinity），都会让 _atomic_write
            # 静默失败或产出别的工具读不了的文件。原实现即使写失败也更新缓存，
            # 造成「界面显示成功、重启后设置丢失」的静默错。这里预检失败就
            # 整体放弃写入，磁盘与缓存保持一致。allow_nan=False 拒绝非标准常量。
            try:
                json.dumps(data, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError) as exc:
                logger.error(f"设置值无法序列化，已拒绝写入：{key}",
                             exc=exc, tag="datastore")
                return
            if not self._atomic_write(self.settings_path, data):
                # 写盘失败（权限/磁盘满）：不要污染缓存，否则内存假成功。
                return
            # 落盘后文件签名已变，主动同步缓存，避免下一次 get 再读一遍磁盘。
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
            self._reload("_presets", self.presets_path)
            before = len(self._presets)
            self._presets = [p for p in self._presets if p.get("id") != preset_id]
            if len(self._presets) != before:
                self._mark_deleted(self.presets_path, preset_id)
                self._save(self.presets_path, self._presets, merge=False)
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
            self._reload("_search_history", self.search_history_path)
            self._search_history = []
            self._mark_cleared(self.search_history_path)
            self._save(self.search_history_path, self._search_history, merge=False)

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
            self._reload("_bookmarks", self.bookmarks_path)
            before = len(self._bookmarks)
            self._bookmarks = [b for b in self._bookmarks if b.get("id") != book_id]
            if len(self._bookmarks) != before:
                self._mark_deleted(self.bookmarks_path, book_id)
                self._save(self.bookmarks_path, self._bookmarks, merge=False)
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
            self._reload("_follow", self.follow_path)
            before = len(self._follow)
            self._follow = [f for f in self._follow if f.get("id") != follow_id]
            if len(self._follow) != before:
                self._mark_deleted(self.follow_path, follow_id)
                self._save(self.follow_path, self._follow, merge=False)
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
