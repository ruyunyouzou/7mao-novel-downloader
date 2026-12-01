# -*- coding: utf-8 -*-
"""书源存储：复用宿主 DataStore，不额外写文件到安装目录。"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

try:
    from gui.datastore import DataStore
except ImportError:  # 顶层模块加载兜底
    from datastore import DataStore  # type: ignore

_KEY = "legado_sources_json"


class SourceStore:
    """管理用户导入的阅读书源 JSON。"""

    def __init__(self, store: Optional[Any] = None) -> None:
        self.store = store or DataStore()

    # ---------------------------------------------------------------- 读写

    def _load(self) -> List[Dict[str, Any]]:
        try:
            raw = self.store.settings_get(_KEY, "[]")
            data = json.loads(raw) if isinstance(raw, str) else raw
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _save(self, items: List[Dict[str, Any]]) -> None:
        self.store.settings_set(_KEY, json.dumps(items, ensure_ascii=False))

    # ---------------------------------------------------------------- 查询

    def all(self) -> List[Dict[str, Any]]:
        return self._load()

    def enabled(self) -> List[Dict[str, Any]]:
        return [x for x in self._load() if x.get("enabled", True)]

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        for item in self._load():
            if str(item.get("name")) == str(name):
                return item
        return None

    # ---------------------------------------------------------------- 修改

    def add_json(self, json_text: str, origin: str = "") -> Dict[str, Any]:
        """导入 JSON：可以是单个书源 dict，也可以是书源数组。返回统计。"""
        data = json.loads(json_text)
        items = data if isinstance(data, list) else [data]
        added: List[str] = []
        skipped: List[str] = []
        current = self._load()
        known = {str(x.get("name")) for x in current}
        for src in items:
            if not isinstance(src, dict) or not src.get("bookSourceName"):
                skipped.append("无名书源")
                continue
            name = str(src["bookSourceName"])
            if name in known:
                skipped.append(name)
                continue
            current.append({
                "name": name,
                "origin": str(origin or ""),
                "enabled": True,
                "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "data": src,
            })
            known.add(name)
            added.append(name)
        self._save(current)
        return {"added": added, "skipped": skipped, "total": len(current)}

    def remove(self, name: str) -> bool:
        current = self._load()
        left = [x for x in current if str(x.get("name")) != str(name)]
        if len(left) == len(current):
            return False
        self._save(left)
        return True

    def set_enabled(self, name: str, enabled: bool) -> bool:
        current = self._load()
        hit = False
        for item in current:
            if str(item.get("name")) == str(name):
                item["enabled"] = bool(enabled)
                hit = True
        if hit:
            self._save(current)
        return hit

    def clear(self) -> None:
        self._save([])
