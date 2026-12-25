"""
ItemStore — 磁力链接中央存储（深模块）

可替换适配器：
- InMemoryItemStore: 内存实现（测试/无盘模式）
- SQLiteItemStore: 持久化实现（SQLAlchemy 2.x Core Async + aiosqlite 统一连接池）
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import heapq
import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError as SAOperationalError

from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.models import (
    STATUS_BUCKET_STATUSES,
    SYNC_ACTIVE_STATUSES,
    MagnetItem,
    TaskStatus,
    bucket_counts_from_by_status,
)
from magnet_harvester.utils.timeutil import iso_utc, parse_iso_utc, utc_now
from magnet_harvester.utils.url_validator import sanitize_detail_url

log = logging.getLogger(__name__)

# 同步分页必须走部分索引：优化器在状态索引与部分索引之间可能选错，选错就会
# 全表扫 + 临时 B-tree 排序；这里显式钉住索引，索引不存在时直接报错而不是悄悄退化。
_SYNC_PAGE_SQL = (
    "SELECT * FROM magnet_items INDEXED BY idx_magnet_items_sync "
    "WHERE {where} ORDER BY hash ASC LIMIT :limit"
)

_SCHEMA_KEY = "magnet_items"


_ASCII_UPPER_TO_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_KNOWN_STATUS_VALUES = frozenset(st.value for st in TaskStatus)


def _name_nocase(value: str) -> str:
    """与 SQLite COLLATE NOCASE 完全等价的 ASCII 大小写折叠。"""
    return value.translate(_ASCII_UPPER_TO_LOWER)


def _item_name_key(item: MagnetItem) -> tuple[str, str]:
    return (_name_nocase(item.name), item.hash)


def encode_items_cursor(order: str, item: MagnetItem) -> str:
    """按排序方式编码复合 Keyset 游标（Base64 URL-safe JSON）。"""
    if order == "newest":
        payload = {
            "o": "newest",
            "c": iso_utc(item.created_at),
            "u": iso_utc(item.updated_at),
            "h": item.hash,
        }
    elif order == "name":
        payload = {
            "o": "name",
            "n": _name_nocase(item.name),
            "h": item.hash,
        }
    else:
        raise ValueError(f"不支持的排序方式: {order}")
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_items_cursor(cursor: str, expected_order: str) -> dict[str, str]:
    """解码并校验复合 Keyset 游标；畸形或排序标识不匹配一律抛 ValueError。"""
    if not isinstance(cursor, str) or not cursor or len(cursor) > 1024:
        raise ValueError("游标格式无效")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise ValueError("游标解码失败") from exc
    if not isinstance(data, dict):
        raise ValueError("游标载荷不是对象")
    order = data.get("o")
    if order != expected_order:
        raise ValueError(f"游标排序方式（{order}）与当前请求 order（{expected_order}）不匹配")
    if expected_order == "newest":
        c, u, h = data.get("c"), data.get("u"), data.get("h")
        if not (isinstance(c, str) and isinstance(u, str) and isinstance(h, str) and h):
            raise ValueError("newest 游标缺少必要字段")
        return {"o": "newest", "c": c, "u": u, "h": h}
    if expected_order == "name":
        n, h = data.get("n"), data.get("h")
        if not (isinstance(n, str) and isinstance(h, str) and h):
            raise ValueError("name 游标缺少必要字段")
        return {"o": "name", "n": n, "h": h}
    raise ValueError(f"不支持的排序方式: {expected_order}")


def _resolve_status_filter(
    *,
    status: Optional[str] = None,
    status_bucket: Optional[str] = None,
    allowed_statuses: Optional[set[str]] = None,
) -> tuple[bool, Optional[set[str]], bool]:
    """合并 status / status_bucket / allowed_statuses 约束。

    返回 ``(match_none, include_set, unknown_only)``：
    - ``match_none=True`` 表示交集为空，无需查表直接返回空结果；
    - ``unknown_only=True`` 表示只匹配不在 ``TaskStatus`` 枚举里的未知状态；
    - 否则 ``include_set`` 为 None（不限状态）或精确允许的状态集合。
    """
    unknown_only = False
    resolved: set[str] | None = None

    if status and status != "all":
        resolved = {status}

    if status_bucket and status_bucket != "all":
        if status_bucket == "unknown":
            if resolved is not None:
                resolved = {s for s in resolved if s not in _KNOWN_STATUS_VALUES}
                if not resolved:
                    return True, None, False
            else:
                unknown_only = True
        elif status_bucket in STATUS_BUCKET_STATUSES:
            bucket_set = set(STATUS_BUCKET_STATUSES[status_bucket])
            resolved = bucket_set if resolved is None else (resolved & bucket_set)
            if not resolved:
                return True, None, False
        else:
            raise ValueError(f"Invalid status_bucket: {status_bucket}")

    if allowed_statuses is not None:
        if unknown_only:
            allowed_unknown = {s for s in allowed_statuses if s not in _KNOWN_STATUS_VALUES}
            if not allowed_unknown:
                return True, None, False
            unknown_only = False
            resolved = allowed_unknown
        else:
            resolved = (
                set(allowed_statuses) if resolved is None else (resolved & set(allowed_statuses))
            )
            if not resolved:
                return True, None, False

    return False, resolved, unknown_only


def _escape_like(s: str) -> str:
    """转义 SQL LIKE 通配符 % 和 _，防止用户输入被解释为模式匹配。"""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _prefix_range_clause(prefix: str) -> tuple[str, dict[str, Any]]:
    """构造命中 PRIMARY KEY(hash) B-tree 索引的范围谓词（兼容大小写十六进制测试数据）。"""
    if not prefix:
        return "1 = 1", {}
    variants = list(dict.fromkeys([prefix, prefix.lower(), prefix.upper()]))
    clauses: list[str] = []
    params: dict[str, Any] = {}
    for idx, p in enumerate(variants):
        lo_k = f"lo_{idx}"
        params[lo_k] = p
        last_cp = ord(p[-1])
        if last_cp >= 0x10FFFF:
            clauses.append(f"(hash >= :{lo_k})")
        else:
            hi = p[:-1] + chr(last_cp + 1)
            hi_k = f"hi_{idx}"
            clauses.append(f"(hash >= :{lo_k} AND hash < :{hi_k})")
            params[hi_k] = hi
    return "(" + " OR ".join(clauses) + ")", params


def _validated_update(item: MagnetItem, fields: dict) -> MagnetItem | None:
    """构造经过 Pydantic 校验的新条目，不修改原对象；自动递增乐观锁 version。"""
    if (
        "hash" in fields
        or "version" in fields
        or any(key not in MagnetItem.model_fields for key in fields)
    ):
        return None
    data = item.model_dump()
    data.update(fields)
    data["version"] = item.version + 1
    data["updated_at"] = utc_now()
    try:
        return MagnetItem.model_validate(data)
    except ValidationError:
        return None


@dataclass
class StoreStats:
    total: int = 0
    by_category: Dict[str, int] = field(default_factory=dict)
    by_status: Dict[str, int] = field(default_factory=dict)
    pending_count: int = 0

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "by_category": dict(self.by_category),
            "by_status": dict(self.by_status),
            "pending_count": self.pending_count,
        }


class _ItemStoreBackend(Protocol):
    """Module-internal synchronous adapter interface."""

    def add(self, item: MagnetItem) -> bool: ...
    def get(self, hash_key: str) -> Optional[MagnetItem]: ...
    def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]: ...
    def update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]: ...
    def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]: ...
    def remove(self, hash_key: str) -> bool: ...
    def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]: ...
    def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]: ...
    def get_pending(self) -> List[MagnetItem]: ...
    def get_hashes_by_prefix(self, prefix: str) -> List[str]: ...
    def list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]: ...
    def recent(self, limit: int = 10) -> List[MagnetItem]: ...
    @property
    def count(self) -> int: ...
    def count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple: ...
    def query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]: ...
    def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]: ...
    def page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]: ...
    def stats(self) -> StoreStats: ...
    def clear(self) -> int: ...


class ItemStore(Protocol):
    """Typed async interface for Magnet item persistence and queries."""

    async def add(self, item: MagnetItem) -> bool: ...
    async def get(self, hash_key: str) -> Optional[MagnetItem]: ...
    async def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]: ...
    async def update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]: ...
    async def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]: ...
    async def remove(self, hash_key: str) -> bool: ...
    async def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]: ...
    async def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]: ...
    async def get_pending(self) -> List[MagnetItem]: ...
    async def get_hashes_by_prefix(self, prefix: str) -> List[str]: ...
    async def list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]: ...
    async def recent(self, limit: int = 10) -> List[MagnetItem]: ...
    async def count(self) -> int: ...
    async def count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple: ...
    async def query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]: ...
    async def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]: ...
    async def page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]: ...
    async def stats(self) -> StoreStats: ...
    async def clear(self) -> int: ...


class AsyncItemStore:
    """Typed async interface over a Magnet item store adapter.

    当后端提供原生 SQLAlchemy Core Async (`a_*`) 方法时直接异步执行（零线程池跳转）；
    内存后端或自定义同步测试桩走轻量同步/线程池回退。
    """

    def __init__(self, backend: _ItemStoreBackend):
        self._backend = backend

    async def _invoke(self, name: str, /, *args, **kwargs):
        native_async = getattr(self._backend, f"a_{name}", None)
        if callable(native_async):
            return await native_async(*args, **kwargs)
        operation = getattr(self._backend, name)
        if getattr(self._backend, "blocks_event_loop", False):
            return await asyncio.to_thread(operation, *args, **kwargs)
        return operation(*args, **kwargs)

    async def add(self, item: MagnetItem) -> bool:
        return await self._invoke("add", item)

    async def get(self, hash_key: str) -> Optional[MagnetItem]:
        return await self._invoke("get", hash_key)

    async def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]:
        return await self._invoke("get_many", hashes)

    async def update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        if expected_version is not None:
            return await self._invoke(
                "update", hash_key, expected_version=expected_version, **fields
            )
        return await self._invoke("update", hash_key, **fields)

    async def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        """仅当当前状态（及可选乐观锁版本）匹配时原子更新。"""
        if expected_version is not None:
            return await self._invoke(
                "update_if_status",
                hash_key,
                expected_statuses,
                expected_version=expected_version,
                **fields,
            )
        return await self._invoke(
            "update_if_status",
            hash_key,
            expected_statuses,
            **fields,
        )

    async def remove(self, hash_key: str) -> bool:
        return await self._invoke("remove", hash_key)

    async def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]:
        return await self._invoke(
            "list",
            category=category,
            status=status,
            limit=limit,
        )

    async def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]:
        return await self._invoke("search", query, limit=limit)

    async def get_pending(self) -> List[MagnetItem]:
        return await self._invoke("get_pending")

    async def get_hashes_by_prefix(self, prefix: str) -> List[str]:
        return await self._invoke("get_hashes_by_prefix", prefix)

    async def list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]:
        return await self._invoke("list_for_sync", after_hash=after_hash, limit=limit)

    async def recent(self, limit: int = 10) -> List[MagnetItem]:
        return await self._invoke("recent", limit)

    async def count(self) -> int:
        native_async = getattr(self._backend, "a_count", None)
        if callable(native_async):
            return await native_async()
        if getattr(self._backend, "blocks_event_loop", False):
            return await asyncio.to_thread(getattr, self._backend, "count")
        return self._backend.count

    async def count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple:
        return await self._invoke(
            "count_and_page",
            category=category,
            status=status,
            limit=limit,
            offset=offset,
            order=order,
        )

    async def query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]:
        return await self._invoke(
            "query_items_page",
            category=category,
            status=status,
            status_bucket=status_bucket,
            q=q,
            limit=limit,
            offset=offset,
            order=order,
            cursor=cursor,
        )

    async def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]:
        return await self._invoke(
            "query_filtered_hashes",
            category=category,
            status_bucket=status_bucket,
            q=q,
            allowed_statuses=allowed_statuses,
            after_hash=after_hash,
            limit=limit,
        )

    async def page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]:
        return await self._invoke(
            "page_after_hash",
            after_hash=after_hash,
            limit=limit,
        )

    async def stats(self) -> StoreStats:
        return await self._invoke("stats")

    async def clear(self) -> int:
        return await self._invoke("clear")


class InMemoryItemStore:
    """ItemStore 的默认内存适配器。"""

    blocks_event_loop = False

    def __init__(self):
        self._items: Dict[str, MagnetItem] = {}
        self._lock = threading.Lock()

    def add(self, item: MagnetItem) -> bool:
        with self._lock:
            if item.hash in self._items:
                return False
            self._items[item.hash] = item
            return True

    def get(self, hash_key: str) -> Optional[MagnetItem]:
        with self._lock:
            return self._items.get(hash_key)

    def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]:
        with self._lock:
            return {h: self._items[h] for h in dict.fromkeys(hashes) if h in self._items}

    def update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        with self._lock:
            item = self._items.get(hash_key)
            if not item:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            self._items[hash_key] = new_item
            return new_item

    def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        if not expected_statuses:
            return None
        with self._lock:
            item = self._items.get(hash_key)
            if item is None or item.status not in expected_statuses:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            self._items[hash_key] = new_item
            return new_item

    def remove(self, hash_key: str) -> bool:
        with self._lock:
            if hash_key in self._items:
                del self._items[hash_key]
                return True
            return False

    def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]:
        if limit <= 0:
            return []
        with self._lock:
            return heapq.nsmallest(
                limit,
                self._iter_filtered_items(category=category, status=status),
                key=_item_name_key,
            )

    def _iter_filtered_items(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
    ) -> Iterable[MagnetItem]:
        status_set: set[str] | None = None
        if isinstance(status, (list, set, frozenset, tuple)):
            if not status:
                return
            status_set = set(status)
        elif status and status != "all":
            status_set = {status}

        for item in self._items.values():
            if category and item.category != category:
                continue
            if status_set is not None and item.status.value not in status_set:
                continue
            yield item

    def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]:
        if limit is not None and limit <= 0:
            return []
        q = query.lower()
        with self._lock:
            results = [i for i in self._items.values() if q in i.name.lower()]
        if limit is not None:
            return results[:limit]
        return results

    def get_pending(self) -> List[MagnetItem]:
        with self._lock:
            return [
                i for i in self._items.values() if i.status == TaskStatus.pending and i.category
            ]

    def recent(self, limit: int = 10) -> List[MagnetItem]:
        if limit <= 0:
            return []
        with self._lock:
            ordered = sorted(
                self._items.values(),
                key=lambda i: (i.created_at, i.updated_at),
                reverse=True,
            )
            return ordered[:limit]

    def get_hashes_by_prefix(self, prefix: str) -> List[str]:
        p = prefix.lower()
        with self._lock:
            return [h for h in self._items.keys() if h.lower().startswith(p)]

    def list_for_sync(self, after_hash: Optional[str] = None, limit: int = 500) -> List[MagnetItem]:
        if limit <= 0:
            return []
        active = set(SYNC_ACTIVE_STATUSES)
        with self._lock:
            candidates = (
                item
                for item in self._items.values()
                if item.status in active and (after_hash is None or item.hash > after_hash)
            )
            return heapq.nsmallest(limit, candidates, key=lambda item: item.hash)

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple:
        with self._lock:
            filtered = list(self._iter_filtered_items(category=category, status=status))
            if limit <= 0:
                return len(filtered), []
            offset = max(0, offset)
            if order == "newest":
                ordered = sorted(
                    filtered,
                    key=lambda i: (iso_utc(i.created_at), iso_utc(i.updated_at), i.hash),
                    reverse=True,
                )
                return len(filtered), ordered[offset : offset + limit]
            sorted_items = heapq.nsmallest(offset + limit, filtered, key=_item_name_key)
            return len(filtered), sorted_items[offset : offset + limit]

    def _matches_advanced(
        self,
        item: MagnetItem,
        *,
        category: Optional[str],
        include_statuses: Optional[set[str]],
        unknown_only: bool,
        q_lower: str,
    ) -> bool:
        if category and category != "all" and item.category != category:
            return False
        if unknown_only and item.status.value in _KNOWN_STATUS_VALUES:
            return False
        if include_statuses is not None and item.status.value not in include_statuses:
            return False
        if q_lower:
            if (
                q_lower not in (item.name or "").lower()
                and q_lower not in (item.category or "").lower()
                and q_lower not in (item.source_url or "").lower()
            ):
                return False
        return True

    def query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]:
        decoded_cursor = decode_items_cursor(cursor, order) if cursor is not None else None
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status=status,
            status_bucket=status_bucket,
        )
        q_lower = (q or "").strip().lower()
        with self._lock:
            by_status: dict[str, int] = {}
            for item in self._items.values():
                st = item.status.value
                by_status[st] = by_status.get(st, 0) + 1
            counts = bucket_counts_from_by_status(by_status)

            if match_none:
                return 0, [], None, counts

            filtered = [
                item
                for item in self._items.values()
                if self._matches_advanced(
                    item,
                    category=category,
                    include_statuses=include_statuses,
                    unknown_only=unknown_only,
                    q_lower=q_lower,
                )
            ]
            total = len(filtered)
            if limit <= 0:
                return total, [], None, counts

            if order == "newest":
                ordered = sorted(
                    filtered,
                    key=lambda i: (iso_utc(i.created_at), iso_utc(i.updated_at), i.hash),
                    reverse=True,
                )
                if decoded_cursor is not None:
                    bound = (decoded_cursor["c"], decoded_cursor["u"], decoded_cursor["h"])
                    ordered = [
                        i
                        for i in ordered
                        if (iso_utc(i.created_at), iso_utc(i.updated_at), i.hash) < bound
                    ]
                    slice_rows = ordered[: limit + 1]
                else:
                    off = max(0, offset)
                    slice_rows = ordered[off : off + limit + 1]
            else:
                ordered = sorted(filtered, key=_item_name_key)
                if decoded_cursor is not None:
                    bound_name = (decoded_cursor["n"], decoded_cursor["h"])
                    ordered = [i for i in ordered if _item_name_key(i) > bound_name]
                    slice_rows = ordered[: limit + 1]
                else:
                    off = max(0, offset)
                    slice_rows = ordered[off : off + limit + 1]

            has_more = len(slice_rows) > limit
            page_items = slice_rows[:limit]
            next_cursor = (
                encode_items_cursor(order, page_items[-1]) if (has_more and page_items) else None
            )
            return total, page_items, next_cursor, counts

    def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]:
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status_bucket=status_bucket,
            allowed_statuses=allowed_statuses,
        )
        if match_none:
            return 0, [], None
        q_lower = (q or "").strip().lower()
        with self._lock:
            matched_hashes = sorted(
                item.hash
                for item in self._items.values()
                if self._matches_advanced(
                    item,
                    category=category,
                    include_statuses=include_statuses,
                    unknown_only=unknown_only,
                    q_lower=q_lower,
                )
            )
        total = len(matched_hashes)
        if limit <= 0:
            return total, [], None
        if after_hash is not None:
            matched_hashes = [h for h in matched_hashes if h > after_hash]
        slice_hashes = matched_hashes[: limit + 1]
        has_more = len(slice_hashes) > limit
        page_hashes = slice_hashes[:limit]
        next_after = page_hashes[-1] if (has_more and page_hashes) else None
        return total, page_hashes, next_after

    def page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]:
        if limit <= 0:
            return [], None, 0
        with self._lock:
            candidates = (
                item
                for item in self._items.values()
                if after_hash is None or item.hash > after_hash
            )
            page = heapq.nsmallest(limit, candidates, key=lambda item: item.hash)
        last_hash = page[-1].hash if page else None
        return page, last_hash, len(page)

    def stats(self) -> StoreStats:
        with self._lock:
            s = StoreStats()
            for item in self._items.values():
                s.total += 1
                cat = item.category or "未分类"
                s.by_category[cat] = s.by_category.get(cat, 0) + 1
                st = item.status.value
                s.by_status[st] = s.by_status.get(st, 0) + 1
                if item.status == TaskStatus.pending:
                    s.pending_count += 1
            return s

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            return count


# ═══════════════════════════════════════════════════
# SQLiteItemStore — SQLAlchemy 2.x Core Async 持久化适配器
# ═══════════════════════════════════════════════════


class SQLiteItemStore:
    """基于共享 ``SQLiteDatabase``（SQLAlchemy 2.x Core Async + aiosqlite）的持久化存储。"""

    blocks_event_loop = True

    _ADDED_COLUMNS = (
        ("detail_url", "TEXT DEFAULT ''"),
        ("batch_id", "TEXT DEFAULT ''"),
        ("source_kind", "TEXT DEFAULT ''"),
        ("version", "INTEGER NOT NULL DEFAULT 0"),
        ("category_locked", "INTEGER NOT NULL DEFAULT 0"),
    )

    def __init__(
        self,
        db_path: str | Path = "data/magnet_items.db",
        *,
        db: SQLiteDatabase | None = None,
    ):
        self._db_path = Path(db_path) if db is None else Path(db.db_path)
        self._db = db if db is not None else SQLiteDatabase(db_path)
        self._owns_db = db is None
        self._init_db_sync()

    @property
    def db(self) -> SQLiteDatabase:
        return self._db

    async def close(self) -> None:
        """仅当未注入共享引擎而自建引擎时释放连接池。"""
        if self._owns_db:
            await self._db.dispose()

    # ── Schema 初始化与迁移 ──────────────────

    @staticmethod
    def _create_table_sql() -> str:
        return """
            CREATE TABLE IF NOT EXISTS magnet_items (
                hash TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                magnet TEXT NOT NULL,
                size TEXT,
                source_url TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                batch_id TEXT DEFAULT '',
                source_kind TEXT DEFAULT '',
                category TEXT,
                save_path TEXT,
                status TEXT DEFAULT 'pending',
                progress REAL DEFAULT 0.0,
                torrent_state TEXT,
                error_msg TEXT,
                version INTEGER NOT NULL DEFAULT 0,
                category_locked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT,
                updated_at TEXT
            )
        """

    @staticmethod
    def _sync_index_ddl() -> tuple[str, str]:
        sync_statuses = ", ".join(f"'{status}'" for status in SYNC_ACTIVE_STATUSES)
        desired = f"WHERE status IN ({sync_statuses})"
        ddl = f"CREATE INDEX IF NOT EXISTS idx_magnet_items_sync ON magnet_items(hash) {desired}"
        return desired, ddl

    @staticmethod
    def _normalize_naive_timestamps_sql(column: str) -> str:
        """幂等补齐历史遗留 naive UTC 时间戳的 +00:00 后缀，防止 newest 游标字典序死循环。"""
        return (
            f"UPDATE magnet_items "
            f"SET {column} = REPLACE(SUBSTR({column}, 1, 11), ' ', 'T') || SUBSTR({column}, 12) || '+00:00' "
            f"WHERE {column} IS NOT NULL AND LENGTH({column}) >= 19 "
            f"AND SUBSTR({column}, 11, 1) IN ('T', ' ') "
            f"AND INSTR(SUBSTR({column}, 12), '+') = 0 "
            f"AND INSTR(SUBSTR({column}, 12), '-') = 0 "
            f"AND INSTR(UPPER(SUBSTR({column}, 12)), 'Z') = 0"
        )

    def _init_db_sync(self) -> None:
        with self._db.sync_write_tx() as conn:
            conn.exec_driver_sql(self._create_table_sql())
            existing = {
                row[1] for row in conn.exec_driver_sql("PRAGMA table_info(magnet_items)").fetchall()
            }
            for name, ddl in self._ADDED_COLUMNS:
                if name not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE magnet_items ADD COLUMN {name} {ddl}")
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_status ON magnet_items(status)"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_category ON magnet_items(category)"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_created_at "
                "ON magnet_items(created_at DESC, updated_at DESC)"
            )
            conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_name_nocase "
                "ON magnet_items(name COLLATE NOCASE)"
            )
            desired, sync_ddl = self._sync_index_ddl()
            existing_idx = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_magnet_items_sync'"
            ).fetchone()
            if existing_idx is not None and desired not in (existing_idx[0] or ""):
                conn.exec_driver_sql("DROP INDEX idx_magnet_items_sync")
            conn.exec_driver_sql(sync_ddl)
            conn.exec_driver_sql(self._normalize_naive_timestamps_sql("created_at"))
            conn.exec_driver_sql(self._normalize_naive_timestamps_sql("updated_at"))
        self._db.mark_schema_initialized(_SCHEMA_KEY, mode="sync")

    async def ensure_schema(self) -> None:
        if self._db.is_schema_initialized(_SCHEMA_KEY, mode="async"):
            return
        async with self._db.write_tx() as conn:
            await conn.exec_driver_sql(self._create_table_sql())
            rows = (await conn.exec_driver_sql("PRAGMA table_info(magnet_items)")).fetchall()
            existing = {row[1] for row in rows}
            for name, ddl in self._ADDED_COLUMNS:
                if name not in existing:
                    await conn.exec_driver_sql(f"ALTER TABLE magnet_items ADD COLUMN {name} {ddl}")
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_status ON magnet_items(status)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_category ON magnet_items(category)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_created_at "
                "ON magnet_items(created_at DESC, updated_at DESC)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_name_nocase "
                "ON magnet_items(name COLLATE NOCASE)"
            )
            desired, sync_ddl = self._sync_index_ddl()
            existing_idx = (
                await conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_magnet_items_sync'"
                )
            ).fetchone()
            if existing_idx is not None and desired not in (existing_idx[0] or ""):
                await conn.exec_driver_sql("DROP INDEX idx_magnet_items_sync")
            await conn.exec_driver_sql(sync_ddl)
            await conn.exec_driver_sql(self._normalize_naive_timestamps_sql("created_at"))
            await conn.exec_driver_sql(self._normalize_naive_timestamps_sql("updated_at"))
        self._db.mark_schema_initialized(_SCHEMA_KEY, mode="async")

    # ── 行 ↔ 对象 ────────────────────────────

    @staticmethod
    def _item_to_row(item: MagnetItem) -> dict[str, Any]:
        return {
            "hash": item.hash,
            "name": item.name,
            "magnet": item.magnet,
            "size": item.size or "",
            "source_url": item.source_url,
            "detail_url": item.detail_url or "",
            "batch_id": item.batch_id or "",
            "source_kind": item.source_kind or "",
            "category": item.category or "",
            "save_path": item.save_path or "",
            "status": item.status.value,
            "progress": item.progress,
            "torrent_state": item.torrent_state or "",
            "error_msg": item.error_msg or "",
            "version": int(item.version),
            "category_locked": 1 if item.category_locked else 0,
            "created_at": iso_utc(item.created_at),
            "updated_at": iso_utc(item.updated_at),
        }

    @staticmethod
    def _row_to_item(row: Mapping[str, Any] | None) -> MagnetItem | None:
        if row is None:
            return None
        d: dict[str, Any] = dict(row)
        try:
            for field_name in (
                "category",
                "save_path",
                "torrent_state",
                "error_msg",
                "size",
                "detail_url",
                "batch_id",
            ):
                if field_name in d and d[field_name] == "":
                    d[field_name] = None
            raw_detail = d.get("detail_url")
            if raw_detail is not None:
                clean_detail = sanitize_detail_url(raw_detail)
                if clean_detail is None:
                    log.warning(
                        "sqlite 读库净化不安全 detail_url hash=%s",
                        d.get("hash", "unknown"),
                    )
                d["detail_url"] = clean_detail
            d["version"] = int(d.get("version") or 0)
            d["category_locked"] = bool(d.get("category_locked"))
            for field_name in ("created_at", "updated_at"):
                parsed = parse_iso_utc(d.get(field_name))
                if parsed is not None:
                    d[field_name] = parsed
                else:
                    d.pop(field_name, None)
            return MagnetItem(**d)
        except (ValidationError, ValueError, TypeError) as e:
            hash_val = d.get("hash", "unknown")
            log.error("sqlite 行反序列化失败 hash=%s: %s", hash_val, e)
            return None

    @classmethod
    def _build_update_sql(
        cls,
        current_hash: str,
        item: MagnetItem,
        fields: dict,
        *,
        expected_statuses: set[TaskStatus] | None = None,
        expected_version: int | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        serialized = cls._item_to_row(item)
        params: dict[str, Any] = {"current_hash": current_hash}
        assignments: list[str] = []
        for column in dict.fromkeys([*fields, "updated_at"]):
            parameter = f"value_{column}"
            assignments.append(f"{column} = :{parameter}")
            params[parameter] = serialized[column]
        assignments.append("version = version + 1")

        guards = ["hash = :current_hash"]
        if expected_version is not None:
            guards.append("version = :expected_version")
            params["expected_version"] = int(expected_version)

        if expected_statuses is not None:
            if not expected_statuses:
                return None
            names = []
            for index, status in enumerate(
                sorted(expected_statuses, key=lambda value: value.value)
            ):
                name = f"expected_status_{index}"
                names.append(f":{name}")
                params[name] = status.value
            guards.append(f"status IN ({', '.join(names)})")

        sql = (
            f"UPDATE magnet_items SET {', '.join(assignments)} "
            f"WHERE {' AND '.join(guards)} RETURNING *"
        )
        return sql, params

    @staticmethod
    def _build_add_sql() -> str:
        return """INSERT OR IGNORE INTO magnet_items
            (hash, name, magnet, size, source_url, detail_url, batch_id, source_kind,
             category, save_path, status, progress, torrent_state, error_msg,
             version, category_locked, created_at, updated_at)
            VALUES (:hash, :name, :magnet, :size, :source_url, :detail_url, :batch_id,
             :source_kind, :category, :save_path, :status, :progress, :torrent_state,
             :error_msg, :version, :category_locked, :created_at, :updated_at)"""

    @staticmethod
    def _build_list_query(
        category: Optional[str],
        status: Optional[str | list[str] | set[str]],
        limit: int,
    ) -> tuple[str, dict[str, Any]] | None:
        if limit <= 0:
            return None
        conditions: list[str] = []
        params: dict[str, Any] = {"limit": int(limit)}
        if category:
            conditions.append("category = :category")
            params["category"] = category
        if status and status != "all":
            if isinstance(status, (list, set, frozenset, tuple)):
                if not status:
                    return None
                names = []
                for idx, st_val in enumerate(status):
                    k = f"st_{idx}"
                    names.append(f":{k}")
                    params[k] = st_val
                conditions.append(f"status IN ({', '.join(names)})")
            else:
                conditions.append("status = :status")
                params["status"] = status
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        sql = f"SELECT * FROM magnet_items {where} ORDER BY name COLLATE NOCASE ASC LIMIT :limit"
        return sql, params

    @staticmethod
    def _build_count_and_page_queries(
        category: Optional[str],
        status: Optional[str],
        limit: int,
        offset: int,
        order: str,
    ) -> tuple[str, str | None, dict[str, Any], dict[str, Any]]:
        conditions: list[str] = []
        base_params: dict[str, Any] = {}
        if category:
            conditions.append("category = :category")
            base_params["category"] = category
        if status and status != "all":
            conditions.append("status = :status")
            base_params["status"] = status
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        count_sql = f"SELECT COUNT(*) FROM magnet_items {where}"
        if limit <= 0:
            return count_sql, None, base_params, {}
        order_by = (
            "ORDER BY created_at DESC, updated_at DESC, hash DESC"
            if order == "newest"
            else "ORDER BY name COLLATE NOCASE ASC, hash ASC"
        )
        page_sql = f"SELECT * FROM magnet_items {where} {order_by} LIMIT :limit OFFSET :offset"
        page_params = dict(base_params)
        page_params["limit"] = int(limit)
        page_params["offset"] = max(0, int(offset))
        return count_sql, page_sql, base_params, page_params

    @staticmethod
    def _build_advanced_filter_where(
        *,
        category: Optional[str],
        include_statuses: Optional[set[str]],
        unknown_only: bool,
        q: Optional[str],
    ) -> tuple[list[str], dict[str, Any]]:
        conditions: list[str] = []
        params: dict[str, Any] = {}
        if category and category != "all":
            conditions.append("category = :category")
            params["category"] = category
        if unknown_only:
            names = []
            for idx, st in enumerate(sorted(_KNOWN_STATUS_VALUES)):
                k = f"known_st_{idx}"
                names.append(f":{k}")
                params[k] = st
            conditions.append(f"status NOT IN ({', '.join(names)})")
        elif include_statuses is not None:
            names = []
            for idx, st in enumerate(sorted(include_statuses)):
                k = f"st_{idx}"
                names.append(f":{k}")
                params[k] = st
            conditions.append(f"status IN ({', '.join(names)})")
        q_clean = (q or "").strip()
        if q_clean:
            params["q_like"] = f"%{_escape_like(q_clean)}%"
            conditions.append(
                "(LOWER(name) LIKE LOWER(:q_like) ESCAPE '\\' "
                "OR LOWER(COALESCE(category, '')) LIKE LOWER(:q_like) ESCAPE '\\' "
                "OR LOWER(COALESCE(source_url, '')) LIKE LOWER(:q_like) ESCAPE '\\')"
            )
        return conditions, params

    @classmethod
    def _build_query_items_page_sql(
        cls,
        *,
        category: Optional[str],
        include_statuses: Optional[set[str]],
        unknown_only: bool,
        q: Optional[str],
        limit: int,
        offset: int,
        order: str,
        decoded_cursor: Optional[dict[str, str]],
    ) -> tuple[str, str | None, dict[str, Any], dict[str, Any]]:
        base_conditions, base_params = cls._build_advanced_filter_where(
            category=category,
            include_statuses=include_statuses,
            unknown_only=unknown_only,
            q=q,
        )
        base_where = "WHERE " + " AND ".join(base_conditions) if base_conditions else ""
        count_sql = f"SELECT COUNT(*) FROM magnet_items {base_where}"
        if limit <= 0:
            return count_sql, None, base_params, {}

        page_conditions = list(base_conditions)
        page_params = dict(base_params)
        page_params["limit_plus_one"] = int(limit) + 1

        if order == "newest":
            order_by = "ORDER BY created_at DESC, updated_at DESC, hash DESC"
            if decoded_cursor is not None:
                page_conditions.append(
                    "((created_at < :cur_c) "
                    "OR (created_at = :cur_c AND updated_at < :cur_u) "
                    "OR (created_at = :cur_c AND updated_at = :cur_u AND hash < :cur_h))"
                )
                page_params["cur_c"] = decoded_cursor["c"]
                page_params["cur_u"] = decoded_cursor["u"]
                page_params["cur_h"] = decoded_cursor["h"]
        else:
            order_by = "ORDER BY name COLLATE NOCASE ASC, hash ASC"
            if decoded_cursor is not None:
                page_conditions.append(
                    "((name COLLATE NOCASE > CAST(:cur_n AS TEXT) COLLATE NOCASE) "
                    "OR (name COLLATE NOCASE = CAST(:cur_n AS TEXT) COLLATE NOCASE AND hash > :cur_h))"
                )
                page_params["cur_n"] = decoded_cursor["n"]
                page_params["cur_h"] = decoded_cursor["h"]

        page_where = "WHERE " + " AND ".join(page_conditions) if page_conditions else ""
        if decoded_cursor is not None:
            page_sql = f"SELECT * FROM magnet_items {page_where} {order_by} LIMIT :limit_plus_one"
        else:
            page_params["offset"] = max(0, int(offset))
            page_sql = (
                f"SELECT * FROM magnet_items {page_where} {order_by} "
                "LIMIT :limit_plus_one OFFSET :offset"
            )
        return count_sql, page_sql, base_params, page_params

    @staticmethod
    def _build_sync_query(
        after_hash: Optional[str],
        limit: int,
    ) -> tuple[str, dict[str, Any]]:
        status_list = ", ".join(f"'{status}'" for status in SYNC_ACTIVE_STATUSES)
        where = f"status IN ({status_list})"
        params: dict[str, Any] = {"limit": int(limit)}
        if after_hash:
            where += " AND hash > :after_hash"
            params["after_hash"] = after_hash
        return _SYNC_PAGE_SQL.format(where=where), params

    # ── 原生异步接口（SQLAlchemy 2.x Core Async + aiosqlite）────────

    async def a_add(self, item: MagnetItem) -> bool:
        await self.ensure_schema()
        row = self._item_to_row(item)
        try:
            async with self._db.write_tx() as conn:
                result = await conn.execute(text(self._build_add_sql()), row)
                return (result.rowcount or 0) > 0
        except SAOperationalError:
            log.error("sqlite: add(%s) 写入失败，未入库", item.hash[:16], exc_info=True)
            raise
        except (TypeError, ValueError) as e:
            log.error("sqlite: add(%s) 数据序列化错误: %s", item.hash[:16], e, exc_info=True)
            raise

    async def a_get(self, hash_key: str) -> Optional[MagnetItem]:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            result = await conn.execute(
                text("SELECT * FROM magnet_items WHERE hash = :hash"),
                {"hash": hash_key},
            )
            row = result.mappings().fetchone()
            return self._row_to_item(row)

    async def a_get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]:
        await self.ensure_schema()
        unique = list(dict.fromkeys(hashes))
        if not unique:
            return {}
        found: Dict[str, MagnetItem] = {}
        async with self._db.read_tx() as conn:
            for start in range(0, len(unique), 500):
                chunk = unique[start : start + 500]
                params = {f"h_{i}": h for i, h in enumerate(chunk)}
                placeholders = ", ".join(f":h_{i}" for i in range(len(chunk)))
                result = await conn.execute(
                    text(f"SELECT * FROM magnet_items WHERE hash IN ({placeholders})"),
                    params,
                )
                for row in result.mappings().fetchall():
                    item = self._row_to_item(row)
                    if item is not None:
                        found[item.hash] = item
        return found

    async def a_update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        await self.ensure_schema()
        known = MagnetItem.model_fields
        if any(k not in known or k in {"hash", "version"} for k in fields):
            return None
        async with self._db.write_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT * FROM magnet_items WHERE hash = :hash"),
                        {"hash": hash_key},
                    )
                )
                .mappings()
                .fetchone()
            )
            item = self._row_to_item(row)
            if item is None:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            built = self._build_update_sql(
                hash_key, new_item, fields, expected_version=expected_version
            )
            if built is None:
                return None
            sql, params = built
            updated_row = (await conn.execute(text(sql), params)).mappings().fetchone()
            return self._row_to_item(updated_row)

    async def a_update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        await self.ensure_schema()
        if not expected_statuses:
            return None
        known = MagnetItem.model_fields
        if any(k not in known or k in {"hash", "version"} for k in fields):
            return None
        async with self._db.write_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT * FROM magnet_items WHERE hash = :hash"),
                        {"hash": hash_key},
                    )
                )
                .mappings()
                .fetchone()
            )
            item = self._row_to_item(row)
            if item is None or item.status not in expected_statuses:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            built = self._build_update_sql(
                hash_key,
                new_item,
                fields,
                expected_statuses=expected_statuses,
                expected_version=expected_version,
            )
            if built is None:
                return None
            sql, params = built
            updated_row = (await conn.execute(text(sql), params)).mappings().fetchone()
            return self._row_to_item(updated_row)

    async def a_remove(self, hash_key: str) -> bool:
        await self.ensure_schema()
        async with self._db.write_tx() as conn:
            result = await conn.execute(
                text("DELETE FROM magnet_items WHERE hash = :hash"),
                {"hash": hash_key},
            )
            return (result.rowcount or 0) > 0

    async def a_list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]:
        await self.ensure_schema()
        built = self._build_list_query(category, status, limit)
        if built is None:
            return []
        sql, params = built
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def a_search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit is not None and limit <= 0:
            return []
        q = f"%{_escape_like(query)}%"
        sql = "SELECT * FROM magnet_items WHERE LOWER(name) LIKE LOWER(:q) ESCAPE '\\'"
        params: dict[str, Any] = {"q": q}
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = int(limit)
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def a_get_pending(self) -> List[MagnetItem]:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM magnet_items "
                            "WHERE status = :status AND category IS NOT NULL AND category != ''"
                        ),
                        {"status": TaskStatus.pending.value},
                    )
                )
                .mappings()
                .fetchall()
            )
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def a_recent(self, limit: int = 10) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit <= 0:
            return []
        async with self._db.read_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM magnet_items "
                            "ORDER BY created_at DESC, updated_at DESC LIMIT :limit"
                        ),
                        {"limit": int(limit)},
                    )
                )
                .mappings()
                .fetchall()
            )
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def a_get_hashes_by_prefix(self, prefix: str) -> List[str]:
        await self.ensure_schema()
        where, params = _prefix_range_clause(prefix)
        async with self._db.read_tx() as conn:
            rows = (
                await conn.execute(text(f"SELECT hash FROM magnet_items WHERE {where}"), params)
            ).fetchall()
        return [str(r[0]) for r in rows]

    async def a_list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit <= 0:
            return []
        sql, params = self._build_sync_query(after_hash, limit)
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def a_count(self) -> int:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            val = (await conn.execute(text("SELECT COUNT(*) FROM magnet_items"))).scalar()
        return int(val or 0)

    async def a_count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple:
        await self.ensure_schema()
        count_sql, page_sql, base_params, page_params = self._build_count_and_page_queries(
            category, status, limit, offset, order
        )
        async with self._db.read_tx() as conn:
            total = int((await conn.execute(text(count_sql), base_params)).scalar() or 0)
            if page_sql is None:
                return total, []
            rows = (await conn.execute(text(page_sql), page_params)).mappings().fetchall()
        items = [item for r in rows if (item := self._row_to_item(r)) is not None]
        return total, items

    async def a_query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]:
        await self.ensure_schema()
        decoded_cursor = decode_items_cursor(cursor, order) if cursor is not None else None
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status=status,
            status_bucket=status_bucket,
        )
        async with self._db.read_tx() as conn:
            st_rows = (
                (
                    await conn.execute(
                        text("SELECT status, COUNT(*) AS cnt FROM magnet_items GROUP BY status")
                    )
                )
                .mappings()
                .fetchall()
            )
            counts = bucket_counts_from_by_status(
                {str(row["status"]): int(row["cnt"]) for row in st_rows}
            )
            if match_none:
                return 0, [], None, counts
            count_sql, page_sql, base_params, page_params = self._build_query_items_page_sql(
                category=category,
                include_statuses=include_statuses,
                unknown_only=unknown_only,
                q=q,
                limit=limit,
                offset=offset,
                order=order,
                decoded_cursor=decoded_cursor,
            )
            total = int((await conn.execute(text(count_sql), base_params)).scalar() or 0)
            if page_sql is None:
                return total, [], None, counts
            rows = (await conn.execute(text(page_sql), page_params)).mappings().fetchall()
        has_more = len(rows) > limit
        items = [item for r in rows[:limit] if (item := self._row_to_item(r)) is not None]
        next_cursor = encode_items_cursor(order, items[-1]) if (has_more and items) else None
        return total, items, next_cursor, counts

    async def a_query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]:
        await self.ensure_schema()
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status_bucket=status_bucket,
            allowed_statuses=allowed_statuses,
        )
        if match_none:
            return 0, [], None
        base_conditions, base_params = self._build_advanced_filter_where(
            category=category,
            include_statuses=include_statuses,
            unknown_only=unknown_only,
            q=q,
        )
        base_where = "WHERE " + " AND ".join(base_conditions) if base_conditions else ""
        count_sql = f"SELECT COUNT(*) FROM magnet_items {base_where}"
        page_conditions = list(base_conditions)
        page_params = dict(base_params)
        if after_hash is not None:
            page_conditions.append("hash > :after_hash")
            page_params["after_hash"] = after_hash
        page_where = "WHERE " + " AND ".join(page_conditions) if page_conditions else ""
        async with self._db.read_tx() as conn:
            total = int((await conn.execute(text(count_sql), base_params)).scalar() or 0)
            if limit <= 0:
                return total, [], None
            page_params["limit_plus_one"] = int(limit) + 1
            rows = (
                await conn.execute(
                    text(
                        f"SELECT hash FROM magnet_items {page_where} "
                        "ORDER BY hash ASC LIMIT :limit_plus_one"
                    ),
                    page_params,
                )
            ).fetchall()
        has_more = len(rows) > limit
        hashes = [str(r[0]) for r in rows[:limit]]
        next_after = hashes[-1] if (has_more and hashes) else None
        return total, hashes, next_after

    async def a_page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]:
        await self.ensure_schema()
        if limit <= 0:
            return [], None, 0
        sql = "SELECT * FROM magnet_items"
        params: dict[str, Any] = {"limit": int(limit)}
        if after_hash is not None:
            sql += " WHERE hash > :after_hash"
            params["after_hash"] = after_hash
        sql += " ORDER BY hash ASC LIMIT :limit"
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return self._decode_keyset_rows(rows)

    async def a_stats(self) -> StoreStats:
        await self.ensure_schema()
        s = StoreStats()
        async with self._db.read_tx() as conn:
            cat_rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT CASE WHEN category IS NULL OR category = '' "
                            "THEN '未分类' ELSE category END AS cat, "
                            "COUNT(*) AS cnt FROM magnet_items GROUP BY cat"
                        )
                    )
                )
                .mappings()
                .fetchall()
            )
            for row in cat_rows:
                s.by_category[row["cat"]] = int(row["cnt"])

            st_rows = (
                (
                    await conn.execute(
                        text("SELECT status, COUNT(*) AS cnt FROM magnet_items GROUP BY status")
                    )
                )
                .mappings()
                .fetchall()
            )
            for row in st_rows:
                s.by_status[row["status"]] = int(row["cnt"])
            s.total = sum(s.by_status.values())
            s.pending_count = s.by_status.get(TaskStatus.pending.value, 0)
        return s

    async def a_clear(self) -> int:
        await self.ensure_schema()
        async with self._db.write_tx() as conn:
            count = int(
                (await conn.execute(text("SELECT COUNT(*) FROM magnet_items"))).scalar() or 0
            )
            await conn.execute(text("DELETE FROM magnet_items"))
        return count

    @classmethod
    def _decode_keyset_rows(
        cls, rows: list[Mapping[str, Any]]
    ) -> tuple[List[MagnetItem], Optional[str], int]:
        raw_count = len(rows)
        last_raw_hash = str(rows[-1]["hash"]) if rows else None
        items: list[MagnetItem] = []
        corrupt_hashes: list[str] = []
        for row in rows:
            item = cls._row_to_item(row)
            if item is not None:
                items.append(item)
            else:
                corrupt_hashes.append(str(row["hash"]))
        if corrupt_hashes:
            log.warning(
                "sqlite keyset 快照跳过 %d 条损坏行（游标仍正常推进）：%s",
                len(corrupt_hashes),
                ", ".join(corrupt_hashes[:5]),
            )
        return items, last_raw_hash, raw_count

    # ── 同步兼容接口（供遗留同步单测直接调用）────────────────────

    def add(self, item: MagnetItem) -> bool:
        row = self._item_to_row(item)
        try:
            with self._db.sync_write_tx() as conn:
                result = conn.execute(text(self._build_add_sql()), row)
                return (result.rowcount or 0) > 0
        except SAOperationalError:
            log.error("sqlite: add(%s) 写入失败，未入库", item.hash[:16], exc_info=True)
            raise
        except (TypeError, ValueError) as e:
            log.error("sqlite: add(%s) 数据序列化错误: %s", item.hash[:16], e, exc_info=True)
            raise

    def get(self, hash_key: str) -> Optional[MagnetItem]:
        with self._db.sync_read_tx() as conn:
            row = (
                conn.execute(
                    text("SELECT * FROM magnet_items WHERE hash = :hash"),
                    {"hash": hash_key},
                )
                .mappings()
                .fetchone()
            )
            return self._row_to_item(row)

    def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]:
        unique = list(dict.fromkeys(hashes))
        if not unique:
            return {}
        found: Dict[str, MagnetItem] = {}
        with self._db.sync_read_tx() as conn:
            for start in range(0, len(unique), 500):
                chunk = unique[start : start + 500]
                params = {f"h_{i}": h for i, h in enumerate(chunk)}
                placeholders = ", ".join(f":h_{i}" for i in range(len(chunk)))
                rows = (
                    conn.execute(
                        text(f"SELECT * FROM magnet_items WHERE hash IN ({placeholders})"),
                        params,
                    )
                    .mappings()
                    .fetchall()
                )
                for row in rows:
                    item = self._row_to_item(row)
                    if item is not None:
                        found[item.hash] = item
        return found

    def update(
        self,
        hash_key: str,
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        known = MagnetItem.model_fields
        if any(k not in known or k in {"hash", "version"} for k in fields):
            return None
        with self._db.sync_write_tx() as conn:
            row = (
                conn.execute(
                    text("SELECT * FROM magnet_items WHERE hash = :hash"),
                    {"hash": hash_key},
                )
                .mappings()
                .fetchone()
            )
            item = self._row_to_item(row)
            if item is None:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            built = self._build_update_sql(
                hash_key, new_item, fields, expected_version=expected_version
            )
            if built is None:
                return None
            sql, params = built
            updated_row = conn.execute(text(sql), params).mappings().fetchone()
            return self._row_to_item(updated_row)

    def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        if not expected_statuses:
            return None
        known = MagnetItem.model_fields
        if any(k not in known or k in {"hash", "version"} for k in fields):
            return None
        with self._db.sync_write_tx() as conn:
            row = (
                conn.execute(
                    text("SELECT * FROM magnet_items WHERE hash = :hash"),
                    {"hash": hash_key},
                )
                .mappings()
                .fetchone()
            )
            item = self._row_to_item(row)
            if item is None or item.status not in expected_statuses:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            new_item = _validated_update(item, fields)
            if new_item is None:
                return None
            built = self._build_update_sql(
                hash_key,
                new_item,
                fields,
                expected_statuses=expected_statuses,
                expected_version=expected_version,
            )
            if built is None:
                return None
            sql, params = built
            updated_row = conn.execute(text(sql), params).mappings().fetchone()
            return self._row_to_item(updated_row)

    def remove(self, hash_key: str) -> bool:
        with self._db.sync_write_tx() as conn:
            result = conn.execute(
                text("DELETE FROM magnet_items WHERE hash = :hash"),
                {"hash": hash_key},
            )
            return (result.rowcount or 0) > 0

    def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]:
        built = self._build_list_query(category, status, limit)
        if built is None:
            return []
        sql, params = built
        with self._db.sync_read_tx() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]:
        if limit is not None and limit <= 0:
            return []
        q = f"%{_escape_like(query)}%"
        sql = "SELECT * FROM magnet_items WHERE LOWER(name) LIKE LOWER(:q) ESCAPE '\\'"
        params: dict[str, Any] = {"q": q}
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = int(limit)
        with self._db.sync_read_tx() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    def get_pending(self) -> List[MagnetItem]:
        with self._db.sync_read_tx() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT * FROM magnet_items "
                        "WHERE status = :status AND category IS NOT NULL AND category != ''"
                    ),
                    {"status": TaskStatus.pending.value},
                )
                .mappings()
                .fetchall()
            )
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    def recent(self, limit: int = 10) -> List[MagnetItem]:
        if limit <= 0:
            return []
        with self._db.sync_read_tx() as conn:
            rows = (
                conn.execute(
                    text(
                        "SELECT * FROM magnet_items "
                        "ORDER BY created_at DESC, updated_at DESC LIMIT :limit"
                    ),
                    {"limit": int(limit)},
                )
                .mappings()
                .fetchall()
            )
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    def get_hashes_by_prefix(self, prefix: str) -> List[str]:
        where, params = _prefix_range_clause(prefix)
        with self._db.sync_read_tx() as conn:
            rows = conn.execute(
                text(f"SELECT hash FROM magnet_items WHERE {where}"), params
            ).fetchall()
        return [str(r[0]) for r in rows]

    def list_for_sync(self, after_hash: Optional[str] = None, limit: int = 500) -> List[MagnetItem]:
        if limit <= 0:
            return []
        sql, params = self._build_sync_query(after_hash, limit)
        with self._db.sync_read_tx() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    @property
    def count(self) -> int:
        with self._db.sync_read_tx() as conn:
            val = conn.execute(text("SELECT COUNT(*) FROM magnet_items")).scalar()
        return int(val or 0)

    def count_and_page(
        self,
        category: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
    ) -> tuple:
        count_sql, page_sql, base_params, page_params = self._build_count_and_page_queries(
            category, status, limit, offset, order
        )
        with self._db.sync_read_tx() as conn:
            total = int(conn.execute(text(count_sql), base_params).scalar() or 0)
            if page_sql is None:
                return total, []
            rows = conn.execute(text(page_sql), page_params).mappings().fetchall()
        items = [item for r in rows if (item := self._row_to_item(r)) is not None]
        return total, items

    def query_items_page(
        self,
        *,
        category: Optional[str] = None,
        status: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: Optional[str] = None,
    ) -> tuple[int, List[MagnetItem], Optional[str], dict[str, int]]:
        decoded_cursor = decode_items_cursor(cursor, order) if cursor is not None else None
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status=status,
            status_bucket=status_bucket,
        )
        with self._db.sync_read_tx() as conn:
            st_rows = (
                conn.execute(
                    text("SELECT status, COUNT(*) AS cnt FROM magnet_items GROUP BY status")
                )
                .mappings()
                .fetchall()
            )
            counts = bucket_counts_from_by_status(
                {str(row["status"]): int(row["cnt"]) for row in st_rows}
            )
            if match_none:
                return 0, [], None, counts
            count_sql, page_sql, base_params, page_params = self._build_query_items_page_sql(
                category=category,
                include_statuses=include_statuses,
                unknown_only=unknown_only,
                q=q,
                limit=limit,
                offset=offset,
                order=order,
                decoded_cursor=decoded_cursor,
            )
            total = int(conn.execute(text(count_sql), base_params).scalar() or 0)
            if page_sql is None:
                return total, [], None, counts
            rows = conn.execute(text(page_sql), page_params).mappings().fetchall()
        has_more = len(rows) > limit
        items = [item for r in rows[:limit] if (item := self._row_to_item(r)) is not None]
        next_cursor = encode_items_cursor(order, items[-1]) if (has_more and items) else None
        return total, items, next_cursor, counts

    def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[int, List[str], Optional[str]]:
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status_bucket=status_bucket,
            allowed_statuses=allowed_statuses,
        )
        if match_none:
            return 0, [], None
        base_conditions, base_params = self._build_advanced_filter_where(
            category=category,
            include_statuses=include_statuses,
            unknown_only=unknown_only,
            q=q,
        )
        base_where = "WHERE " + " AND ".join(base_conditions) if base_conditions else ""
        count_sql = f"SELECT COUNT(*) FROM magnet_items {base_where}"
        page_conditions = list(base_conditions)
        page_params = dict(base_params)
        if after_hash is not None:
            page_conditions.append("hash > :after_hash")
            page_params["after_hash"] = after_hash
        page_where = "WHERE " + " AND ".join(page_conditions) if page_conditions else ""
        with self._db.sync_read_tx() as conn:
            total = int(conn.execute(text(count_sql), base_params).scalar() or 0)
            if limit <= 0:
                return total, [], None
            page_params["limit_plus_one"] = int(limit) + 1
            rows = conn.execute(
                text(
                    f"SELECT hash FROM magnet_items {page_where} "
                    "ORDER BY hash ASC LIMIT :limit_plus_one"
                ),
                page_params,
            ).fetchall()
        has_more = len(rows) > limit
        hashes = [str(r[0]) for r in rows[:limit]]
        next_after = hashes[-1] if (has_more and hashes) else None
        return total, hashes, next_after

    def page_after_hash(
        self,
        after_hash: Optional[str] = None,
        limit: int = 500,
    ) -> tuple[List[MagnetItem], Optional[str], int]:
        if limit <= 0:
            return [], None, 0
        sql = "SELECT * FROM magnet_items"
        params: dict[str, Any] = {"limit": int(limit)}
        if after_hash is not None:
            sql += " WHERE hash > :after_hash"
            params["after_hash"] = after_hash
        sql += " ORDER BY hash ASC LIMIT :limit"
        with self._db.sync_read_tx() as conn:
            rows = conn.execute(text(sql), params).mappings().fetchall()
        return self._decode_keyset_rows(rows)

    def stats(self) -> StoreStats:
        s = StoreStats()
        with self._db.sync_read_tx() as conn:
            cat_rows = (
                conn.execute(
                    text(
                        "SELECT CASE WHEN category IS NULL OR category = '' "
                        "THEN '未分类' ELSE category END AS cat, "
                        "COUNT(*) AS cnt FROM magnet_items GROUP BY cat"
                    )
                )
                .mappings()
                .fetchall()
            )
            for row in cat_rows:
                s.by_category[row["cat"]] = int(row["cnt"])

            st_rows = (
                conn.execute(
                    text("SELECT status, COUNT(*) AS cnt FROM magnet_items GROUP BY status")
                )
                .mappings()
                .fetchall()
            )
            for row in st_rows:
                s.by_status[row["status"]] = int(row["cnt"])
            s.total = sum(s.by_status.values())
            s.pending_count = s.by_status.get(TaskStatus.pending.value, 0)
        return s

    def clear(self) -> int:
        with self._db.sync_write_tx() as conn:
            count = int(conn.execute(text("SELECT COUNT(*) FROM magnet_items")).scalar() or 0)
            conn.execute(text("DELETE FROM magnet_items"))
        return count


FakeStore = InMemoryItemStore
