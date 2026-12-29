"""
ItemStore — 磁力链接中央存储（原生异步 SQLite，FTS5 trigram 检索 + 行值 Keyset 分页 + 批量写事务）

适配器：
- SQLiteItemStore: 持久化存储（共享 ``SQLiteDatabase``）
- InMemoryItemStore / FakeStore: ``SQLiteItemStore(":memory:")`` 零线程内存库，与文件库共享 100% 相同 SQL/索引/FTS5 语义
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence
from weakref import WeakKeyDictionary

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

# 同步分页必须走部分索引，显式钉住避免优化器退化为全表扫 + 临时 B-tree 排序。
_SYNC_PAGE_SQL = (
    "SELECT * FROM magnet_items INDEXED BY idx_magnet_items_sync "
    "WHERE {where} ORDER BY hash ASC LIMIT :limit"
)

_SCHEMA_KEY = "magnet_items"
_SCHEMA_VERSION = 5

_ASCII_UPPER_TO_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_KNOWN_STATUS_VALUES = frozenset(st.value for st in TaskStatus)
_FAST_DETAIL_URL_RE = re.compile(
    r"^https?://(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
    r"(?:/[^\s\\\x00-\x1f\x7f-\x9f]*)?$"
)

_ADD_SQL = text(
    """INSERT OR IGNORE INTO magnet_items
    (hash, name, magnet, size, source_url, detail_url, batch_id, source_kind,
     category, save_path, status, progress, torrent_state, error_msg,
     version, category_locked, classifying_from_error, created_at, updated_at)
    VALUES (:hash, :name, :magnet, :size, :source_url, :detail_url, :batch_id,
     :source_kind, :category, :save_path, :status, :progress, :torrent_state,
     :error_msg, :version, :category_locked, :classifying_from_error, :created_at, :updated_at)"""
)

_CREATE_TABLE_SQL = """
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
    classifying_from_error INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT '1970-01-01T00:00:00+00:00',
    updated_at TEXT DEFAULT '1970-01-01T00:00:00+00:00'
)
"""

_CREATE_SCHEMA_META_SQL = """
CREATE TABLE IF NOT EXISTS _schema_meta (
    key TEXT PRIMARY KEY,
    version INTEGER NOT NULL
)
"""

_FTS_DDL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS magnet_items_fts USING fts5("
    "name, category, source_url, content='magnet_items', content_rowid='rowid', tokenize='trigram'"
    ")",
    "CREATE TRIGGER IF NOT EXISTS magnet_items_ai AFTER INSERT ON magnet_items BEGIN "
    "INSERT INTO magnet_items_fts(rowid, name, category, source_url) "
    "VALUES (new.rowid, new.name, new.category, new.source_url); END",
    "CREATE TRIGGER IF NOT EXISTS magnet_items_ad AFTER DELETE ON magnet_items BEGIN "
    "INSERT INTO magnet_items_fts(magnet_items_fts, rowid, name, category, source_url) "
    "VALUES ('delete', old.rowid, old.name, old.category, old.source_url); END",
    "CREATE TRIGGER IF NOT EXISTS magnet_items_au "
    "AFTER UPDATE OF name, category, source_url ON magnet_items BEGIN "
    "INSERT INTO magnet_items_fts(magnet_items_fts, rowid, name, category, source_url) "
    "VALUES ('delete', old.rowid, old.name, old.category, old.source_url); "
    "INSERT INTO magnet_items_fts(rowid, name, category, source_url) "
    "VALUES (new.rowid, new.name, new.category, new.source_url); END",
)


def _name_nocase(value: str) -> str:
    """与 SQLite COLLATE NOCASE 完全等价的 ASCII 大小写折叠。"""
    return value.translate(_ASCII_UPPER_TO_LOWER)


def _encode_cursor_payload(payload: dict[str, str]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def encode_items_cursor(
    order: str,
    item: MagnetItem,
    *,
    created_at_raw: str | None = None,
    updated_at_raw: str | None = None,
) -> str:
    """按排序方式编码复合 Keyset 游标（Base64 URL-safe JSON）。"""
    if order == "newest":
        payload = {
            "o": "newest",
            "c": created_at_raw if isinstance(created_at_raw, str) else iso_utc(item.created_at),
            "u": updated_at_raw if isinstance(updated_at_raw, str) else iso_utc(item.updated_at),
            "h": item.hash,
        }
    elif order == "name":
        payload = {"o": "name", "n": _name_nocase(item.name), "h": item.hash}
    else:
        raise ValueError(f"不支持的排序方式: {order}")
    return _encode_cursor_payload(payload)


def _encode_row_cursor(order: str, row: Mapping[str, Any]) -> str | None:
    """直接基于原始 SQL 行编码 Keyset 游标，防止当页末尾历史脏行反序列化失败截断翻页。"""
    raw_hash = str(row.get("hash") or "")
    if not raw_hash:
        return None
    if order == "newest":
        c_val = row.get("created_at")
        u_val = row.get("updated_at")
        raw_c = c_val if isinstance(c_val, str) else ("" if c_val is None else str(c_val))
        raw_u = u_val if isinstance(u_val, str) else ("" if u_val is None else str(u_val))
        return _encode_cursor_payload({"o": "newest", "c": raw_c, "u": raw_u, "h": raw_hash})
    if order == "name":
        raw_n = _name_nocase(str(row.get("name") or ""))
        return _encode_cursor_payload({"o": "name", "n": raw_n, "h": raw_hash})
    raise ValueError(f"不支持的排序方式: {order}")


def decode_items_cursor(cursor: str, expected_order: str) -> dict[str, str]:
    """解码并校验复合 Keyset 游标；畸形或排序标识不匹配一律抛 ValueError。"""
    if not isinstance(cursor, str) or not cursor or len(cursor) > 1024:
        raise ValueError("游标格式无效")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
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
    """合并 status / status_bucket / allowed_statuses 约束。"""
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
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_phrase(q: str, *, column: str | None = None) -> str:
    safe = q.replace("\x00", "")
    quoted = '"' + safe.replace('"', '""') + '"'
    return f"{column} : {quoted}" if column else quoted


def _validated_update(item: MagnetItem, fields: dict) -> MagnetItem | None:
    """构造经过 Pydantic 校验的新条目，不修改原对象；自动递增乐观锁 version 与单调 updated_at。"""
    if (
        "hash" in fields
        or "version" in fields
        or any(key not in MagnetItem.model_fields for key in fields)
    ):
        return None
    data = {name: getattr(item, name) for name in MagnetItem.model_fields}
    data.update(fields)
    data["version"] = item.version + 1
    now = utc_now()
    min_next = item.updated_at + timedelta(milliseconds=1)
    data["updated_at"] = now if now >= min_next else min_next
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


class ItemStore(Protocol):
    """异步中央存储协议（供管道、状态转换与 API 层依赖注入）。"""

    async def add(self, item: MagnetItem) -> bool: ...
    async def add_many(self, items: Iterable[MagnetItem]) -> List[MagnetItem]: ...
    async def get(self, hash_key: str) -> Optional[MagnetItem]: ...
    async def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]: ...
    async def update(
        self, hash_key: str, *, expected_version: int | None = None, **fields
    ) -> Optional[MagnetItem]: ...
    async def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]: ...
    async def update_if_status_many(
        self,
        hashes: Iterable[str],
        expected_statuses: set[TaskStatus],
        *,
        exclude_category_locked: bool = False,
        **fields,
    ) -> List[MagnetItem]: ...
    async def update_many(
        self,
        updates: Sequence[tuple[str, dict[str, Any]]],
        *,
        expected_statuses: set[TaskStatus] | None = None,
        exclude_category_locked: bool = False,
    ) -> List[MagnetItem]: ...
    async def remove(self, hash_key: str) -> bool: ...
    async def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]: ...
    async def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]: ...
    async def recent(self, limit: int = 10) -> List[MagnetItem]: ...
    async def list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]: ...
    async def count(self) -> int: ...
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
        exclude_category_locked: bool = False,
        after_hash: Optional[str] = None,
        limit: int = 500,
        include_total: bool = True,
    ) -> tuple[int, List[str], Optional[str]]: ...
    async def page_after_hash(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> tuple[List[MagnetItem], Optional[str], int]: ...
    async def stats(self) -> StoreStats: ...
    async def category_exists(self, category: str) -> bool: ...
    async def distinct_categories(self) -> List[str]: ...
    async def clear(self) -> int: ...


class SQLiteItemStore:
    """原生异步 SQLite 持久化适配器（共享 ``SQLiteDatabase``，含 FTS5 trigram 与复合 Keyset 索引）。"""

    _ADDED_COLUMNS = (
        ("detail_url", "TEXT DEFAULT ''"),
        ("batch_id", "TEXT DEFAULT ''"),
        ("source_kind", "TEXT DEFAULT ''"),
        ("version", "INTEGER NOT NULL DEFAULT 0"),
        ("category_locked", "INTEGER NOT NULL DEFAULT 0"),
        ("classifying_from_error", "INTEGER NOT NULL DEFAULT 0"),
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
        self._by_status_cache: dict[str, int] | None = None
        self._by_category_cache: dict[str, int] | None = None
        self._cache_gen: int = -1
        self._cache_epoch: int = 0
        self._status_conn_dv: WeakKeyDictionary[Any, int] = WeakKeyDictionary()
        self._category_conn_dv: WeakKeyDictionary[Any, int] = WeakKeyDictionary()

    @property
    def db(self) -> SQLiteDatabase:
        return self._db

    async def close(self) -> None:
        """仅当未注入共享引擎而自建引擎时释放连接池。"""
        if self._owns_db:
            await self._db.dispose()

    # ── Schema 初始化与一次性迁移 ──────────────────

    @staticmethod
    def _sync_index_ddl() -> tuple[str, str]:
        sync_statuses = ", ".join(f"'{status}'" for status in SYNC_ACTIVE_STATUSES)
        desired = f"WHERE status IN ({sync_statuses})"
        return (
            desired,
            f"CREATE INDEX IF NOT EXISTS idx_magnet_items_sync ON magnet_items(hash) {desired}",
        )

    @staticmethod
    def _normalize_naive_timestamps_sql(column: str) -> str:
        return (
            f"UPDATE magnet_items "
            f"SET {column} = REPLACE(SUBSTR({column}, 1, 11), ' ', 'T') || SUBSTR({column}, 12) || '+00:00' "
            f"WHERE {column} IS NOT NULL AND LENGTH({column}) >= 19 "
            f"AND SUBSTR({column}, 11, 1) IN ('T', ' ') "
            f"AND INSTR(SUBSTR({column}, 12), '+') = 0 "
            f"AND INSTR(SUBSTR({column}, 12), '-') = 0 "
            f"AND INSTR(UPPER(SUBSTR({column}, 12)), 'Z') = 0"
        )

    @staticmethod
    def _normalize_space_and_z_timestamps_sql(column: str) -> tuple[str, str]:
        space_to_t = (
            f"UPDATE magnet_items "
            f"SET {column} = SUBSTR({column}, 1, 10) || 'T' || SUBSTR({column}, 12) "
            f"WHERE {column} IS NOT NULL AND LENGTH({column}) >= 19 "
            f"AND SUBSTR({column}, 11, 1) = ' '"
        )
        z_to_offset = (
            f"UPDATE magnet_items "
            f"SET {column} = SUBSTR({column}, 1, LENGTH({column}) - 1) || '+00:00' "
            f"WHERE {column} IS NOT NULL AND LENGTH({column}) >= 20 "
            f"AND SUBSTR({column}, -1, 1) IN ('Z', 'z')"
        )
        return space_to_t, z_to_offset

    @staticmethod
    async def _ensure_index(conn: Any, name: str, required_substr: str, ddl: str) -> None:
        existing = (
            await conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type = 'index' AND name = :name"),
                {"name": name},
            )
        ).fetchone()
        if existing is not None and required_substr not in (existing[0] or ""):
            await conn.exec_driver_sql(f"DROP INDEX {name}")
        await conn.exec_driver_sql(ddl)

    async def ensure_schema(self) -> None:
        if self._db.is_schema_initialized(_SCHEMA_KEY):
            return
        async with self._db.write_tx() as conn:
            if self._db.is_schema_initialized(_SCHEMA_KEY):
                return
            await conn.exec_driver_sql(_CREATE_TABLE_SQL)
            await conn.exec_driver_sql(_CREATE_SCHEMA_META_SQL)
            rows = (await conn.exec_driver_sql("PRAGMA table_info(magnet_items)")).fetchall()
            existing_cols = {row[1] for row in rows}
            for name, ddl in self._ADDED_COLUMNS:
                if name not in existing_cols:
                    await conn.exec_driver_sql(f"ALTER TABLE magnet_items ADD COLUMN {name} {ddl}")

            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_status ON magnet_items(status)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_category ON magnet_items(category)"
            )
            await self._ensure_index(
                conn,
                "idx_magnet_items_created_at",
                "hash DESC",
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_created_at "
                "ON magnet_items(created_at DESC, updated_at DESC, hash DESC)",
            )
            await self._ensure_index(
                conn,
                "idx_magnet_items_name_nocase",
                "hash ASC",
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_name_nocase "
                "ON magnet_items(name COLLATE NOCASE ASC, hash ASC)",
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_cat_status_newest "
                "ON magnet_items(category, status, created_at DESC, updated_at DESC, hash DESC)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_status_newest "
                "ON magnet_items(status, created_at DESC, updated_at DESC, hash DESC)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_cat_name_nocase "
                "ON magnet_items(category, name COLLATE NOCASE ASC, hash ASC)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_magnet_items_status_name_nocase "
                "ON magnet_items(status, name COLLATE NOCASE ASC, hash ASC)"
            )
            desired, sync_ddl = self._sync_index_ddl()
            await self._ensure_index(conn, "idx_magnet_items_sync", desired, sync_ddl)

            for stmt in _FTS_DDL:
                await conn.exec_driver_sql(stmt)

            meta_ver = (
                await conn.execute(
                    text("SELECT version FROM _schema_meta WHERE key = :k"),
                    {"k": _SCHEMA_KEY},
                )
            ).scalar()
            if int(meta_ver or 0) < _SCHEMA_VERSION:
                # 仅在首次升级到当前 schema 版本时执行一次全表时间戳补齐/规范化与 FTS5 重建
                await conn.exec_driver_sql(
                    "UPDATE magnet_items "
                    "SET created_at = COALESCE(NULLIF(created_at, ''), NULLIF(updated_at, ''), '1970-01-01T00:00:00+00:00') "
                    "WHERE created_at IS NULL OR created_at = ''"
                )
                await conn.exec_driver_sql(
                    "UPDATE magnet_items "
                    "SET updated_at = COALESCE(NULLIF(updated_at, ''), NULLIF(created_at, ''), '1970-01-01T00:00:00+00:00') "
                    "WHERE updated_at IS NULL OR updated_at = ''"
                )
                await conn.exec_driver_sql(self._normalize_naive_timestamps_sql("created_at"))
                await conn.exec_driver_sql(self._normalize_naive_timestamps_sql("updated_at"))
                for col_name in ("created_at", "updated_at"):
                    space_sql, z_sql = self._normalize_space_and_z_timestamps_sql(col_name)
                    await conn.exec_driver_sql(space_sql)
                    await conn.exec_driver_sql(z_sql)
                await conn.exec_driver_sql(
                    "INSERT INTO magnet_items_fts(magnet_items_fts) VALUES('rebuild')"
                )
                await conn.execute(
                    text(
                        "INSERT INTO _schema_meta (key, version) VALUES (:k, :v) "
                        "ON CONFLICT(key) DO UPDATE SET version = excluded.version"
                    ),
                    {"k": _SCHEMA_KEY, "v": _SCHEMA_VERSION},
                )
            self._db.mark_schema_initialized(_SCHEMA_KEY)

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
            "classifying_from_error": 1 if item.classifying_from_error else 0,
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
                if d.get(field_name) == "":
                    d[field_name] = None
            raw_detail = d.get("detail_url")
            if raw_detail is not None and not _FAST_DETAIL_URL_RE.match(raw_detail):
                clean_detail = sanitize_detail_url(raw_detail)
                if clean_detail is None:
                    log.warning(
                        "sqlite 读库净化不安全 detail_url hash=%s", d.get("hash", "unknown")
                    )
                d["detail_url"] = clean_detail
            d["version"] = int(d.get("version") or 0)
            d["category_locked"] = bool(d.get("category_locked"))
            d["classifying_from_error"] = bool(d.get("classifying_from_error"))
            for field_name in ("created_at", "updated_at"):
                parsed = parse_iso_utc(d.get(field_name))
                if parsed is not None:
                    d[field_name] = parsed
                else:
                    d.pop(field_name, None)
            return MagnetItem(**d)
        except (ValidationError, ValueError, TypeError) as e:
            log.error("sqlite 行反序列化失败 hash=%s: %s", d.get("hash", "unknown"), e)
            return None

    # ── SQL 构造器 ───────────────────────────

    @classmethod
    def _build_update_sql(
        cls,
        current_hash: str,
        item: MagnetItem,
        fields: dict,
        *,
        expected_statuses: set[TaskStatus] | None = None,
        expected_version: int | None = None,
        exclude_category_locked: bool = False,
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
        if exclude_category_locked:
            guards.append("category_locked = 0")
        if expected_version is not None:
            guards.append("version = :expected_version")
            params["expected_version"] = int(expected_version)
        if expected_statuses is not None:
            if not expected_statuses:
                return None
            names = []
            for idx, st in enumerate(sorted(expected_statuses, key=lambda v: v.value)):
                k = f"expected_status_{idx}"
                names.append(f":{k}")
                params[k] = st.value
            guards.append(f"status IN ({', '.join(names)})")

        sql = f"UPDATE magnet_items SET {', '.join(assignments)} WHERE {' AND '.join(guards)}"
        return sql, params

    @staticmethod
    def _build_advanced_filter_where(
        *,
        category: Optional[str],
        include_statuses: Optional[set[str]],
        unknown_only: bool,
        q: Optional[str],
        exclude_category_locked: bool = False,
    ) -> tuple[list[str], dict[str, Any]]:
        conditions: list[str] = []
        params: dict[str, Any] = {}
        if exclude_category_locked:
            conditions.append("category_locked = 0")
        if category and category != "all":
            conditions.append("category = :category")
            params["category"] = category
        if unknown_only:
            names = []
            for idx, st in enumerate(sorted(_KNOWN_STATUS_VALUES)):
                k = f"known_st_{idx}"
                names.append(f":{k}")
                params[k] = st
            conditions.append(f"(status IS NULL OR status NOT IN ({', '.join(names)}))")
        elif include_statuses is not None:
            names = []
            for idx, st in enumerate(sorted(include_statuses)):
                k = f"st_{idx}"
                names.append(f":{k}")
                params[k] = st
            conditions.append(f"status IN ({', '.join(names)})")
        if q is not None and "\x00" in q:
            conditions.append("1 = 0")
            return conditions, params
        q_clean = (q or "").strip()
        if q_clean:
            if len(q_clean) >= 3:
                params["q_fts"] = _fts_phrase(q_clean)
                conditions.append(
                    "rowid IN (SELECT rowid FROM magnet_items_fts WHERE magnet_items_fts MATCH :q_fts)"
                )
            else:
                params["q_like"] = f"%{_escape_like(q_clean)}%"
                conditions.append(
                    "(LOWER(name) LIKE LOWER(:q_like) ESCAPE '\\' "
                    "OR LOWER(COALESCE(category, '')) LIKE LOWER(:q_like) ESCAPE '\\' "
                    "OR LOWER(COALESCE(source_url, '')) LIKE LOWER(:q_like) ESCAPE '\\')"
                )
        return conditions, params

    # ── 写接口（单条 + 批量单事务）────────────────

    async def add(self, item: MagnetItem) -> bool:
        await self.ensure_schema()
        row = self._item_to_row(item)
        try:
            async with self._db.write_tx() as conn:
                result = await conn.execute(_ADD_SQL, row)
                return (result.rowcount or 0) > 0
        except (SAOperationalError, sqlite3.OperationalError):
            log.error("sqlite: add(%s) 写入失败，未入库", item.hash[:16], exc_info=True)
            raise
        except (TypeError, ValueError) as e:
            log.error("sqlite: add(%s) 数据序列化错误: %s", item.hash[:16], e, exc_info=True)
            raise

    async def add_many(self, items: Iterable[MagnetItem]) -> List[MagnetItem]:
        """单事务批量写入，返回实际新入库的条目（自动去重，不覆盖已有记录）。"""
        await self.ensure_schema()
        unique_map: dict[str, MagnetItem] = {}
        for item in items:
            unique_map.setdefault(item.hash, item)
        if not unique_map:
            return []
        hashes = list(unique_map.keys())
        async with self._db.write_tx() as conn:
            existing: set[str] = set()
            for start in range(0, len(hashes), 500):
                chunk = hashes[start : start + 500]
                params = {f"h_{i}": h for i, h in enumerate(chunk)}
                placeholders = ", ".join(f":h_{i}" for i in range(len(chunk)))
                rows = (
                    await conn.execute(
                        text(f"SELECT hash FROM magnet_items WHERE hash IN ({placeholders})"),
                        params,
                    )
                ).fetchall()
                existing.update(str(r[0]) for r in rows)
            new_items = [it for h, it in unique_map.items() if h not in existing]
            if new_items:
                await conn.execute(_ADD_SQL, [self._item_to_row(it) for it in new_items])
        return new_items

    async def _update_impl(
        self,
        hash_key: str,
        fields: dict[str, Any],
        *,
        expected_statuses: set[TaskStatus] | None = None,
        expected_version: int | None = None,
    ) -> Optional[MagnetItem]:
        await self.ensure_schema()
        if expected_statuses is not None and not expected_statuses:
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
            if item is None:
                return None
            if expected_statuses is not None and item.status not in expected_statuses:
                return None
            if expected_version is not None and item.version != expected_version:
                return None
            effective_fields = dict(fields)
            if (
                item.classifying_from_error
                and "status" in effective_fields
                and effective_fields["status"] != TaskStatus.classifying
                and "classifying_from_error" not in effective_fields
            ):
                effective_fields["classifying_from_error"] = False
            new_item = _validated_update(item, effective_fields)
            if new_item is None:
                return None
            built = self._build_update_sql(
                hash_key,
                new_item,
                effective_fields,
                expected_statuses=expected_statuses,
                expected_version=expected_version,
            )
            if built is None:
                return None
            sql, params = built
            result = await conn.execute(text(sql), params)
            return new_item if (result.rowcount or 0) > 0 else None

    async def update(
        self, hash_key: str, *, expected_version: int | None = None, **fields
    ) -> Optional[MagnetItem]:
        return await self._update_impl(hash_key, fields, expected_version=expected_version)

    async def update_if_status(
        self,
        hash_key: str,
        expected_statuses: set[TaskStatus],
        *,
        expected_version: int | None = None,
        **fields,
    ) -> Optional[MagnetItem]:
        return await self._update_impl(
            hash_key,
            fields,
            expected_statuses=expected_statuses,
            expected_version=expected_version,
        )

    async def update_if_status_many(
        self,
        hashes: Iterable[str],
        expected_statuses: set[TaskStatus],
        *,
        exclude_category_locked: bool = False,
        **fields,
    ) -> List[MagnetItem]:
        """单事务批量 CAS 状态迁移（例如 500 条批量进入 classifying），返回成功更新的条目。"""
        unique = list(dict.fromkeys(hashes))
        if not unique or not expected_statuses:
            return []
        return await self.update_many(
            [(h, fields) for h in unique],
            expected_statuses=expected_statuses,
            exclude_category_locked=exclude_category_locked,
        )

    async def _fetch_items_in_tx(self, conn: Any, hashes: Sequence[str]) -> dict[str, MagnetItem]:
        current_map: dict[str, MagnetItem] = {}
        for start in range(0, len(hashes), 500):
            chunk = hashes[start : start + 500]
            params = {f"h_{i}": h for i, h in enumerate(chunk)}
            placeholders = ", ".join(f":h_{i}" for i in range(len(chunk)))
            rows = (
                (
                    await conn.execute(
                        text(f"SELECT * FROM magnet_items WHERE hash IN ({placeholders})"),
                        params,
                    )
                )
                .mappings()
                .fetchall()
            )
            for row in rows:
                item = self._row_to_item(row)
                if item is not None:
                    current_map[item.hash] = item
        return current_map

    async def _execute_plans_in_tx(
        self,
        conn: Any,
        plans: Sequence[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]],
    ) -> List[MagnetItem]:
        runs: list[tuple[str, list[dict[str, Any]]]] = []
        run_sql = ""
        run_params: list[dict[str, Any]] = []
        run_hashes: set[str] = set()
        updated_items: List[MagnetItem] = []
        for hash_key, new_item, fields, expected_statuses, exclude_locked in plans:
            built = self._build_update_sql(
                hash_key,
                new_item,
                fields,
                expected_statuses=expected_statuses,
                exclude_category_locked=exclude_locked,
            )
            if built is None:
                continue
            sql, params = built
            if sql != run_sql or hash_key in run_hashes:
                if run_params:
                    runs.append((run_sql, run_params))
                run_sql = sql
                run_params = [params]
                run_hashes = {hash_key}
            else:
                run_params.append(params)
                run_hashes.add(hash_key)
            updated_items.append(new_item)
        if run_params:
            runs.append((run_sql, run_params))
        for sql, batch_params in runs:
            await conn.execute(text(sql), batch_params)
        return updated_items

    async def start_classifying_many(
        self,
        hashes: Iterable[str],
        *,
        exclude_category_locked: bool = False,
    ) -> List[MagnetItem]:
        """单写事务原子进入 classifying：error 态保留进度/状态/错误并记录 classifying_from_error=1。"""
        await self.ensure_schema()
        unique = list(dict.fromkeys(hashes))
        if not unique:
            return []
        async with self._db.write_tx() as conn:
            current_map = await self._fetch_items_in_tx(conn, unique)
            plans: list[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]] = []
            for hash_key in unique:
                item = current_map.get(hash_key)
                if item is None or item.status not in {TaskStatus.pending, TaskStatus.error}:
                    continue
                if exclude_category_locked and item.category_locked:
                    continue
                if item.status == TaskStatus.error:
                    fields: dict[str, Any] = {
                        "status": TaskStatus.classifying,
                        "classifying_from_error": True,
                    }
                else:
                    fields = {
                        "status": TaskStatus.classifying,
                        "error_msg": None,
                        "classifying_from_error": False,
                    }
                new_item = _validated_update(item, fields)
                if new_item is None:
                    continue
                plans.append((hash_key, new_item, fields, {item.status}, exclude_category_locked))
            return await self._execute_plans_in_tx(conn, plans)

    async def finish_classifying_many(
        self,
        results: Sequence[tuple[str, str, str]],
    ) -> List[MagnetItem]:
        """单写事务原子落盘分类结果：classifying_from_error=1 恢复 error 原态并保留进度/错误。"""
        await self.ensure_schema()
        deduped: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for hash_key, category, save_path in results:
            if hash_key in seen:
                continue
            seen.add(hash_key)
            deduped.append((hash_key, category, save_path))
        if not deduped:
            return []
        async with self._db.write_tx() as conn:
            current_map = await self._fetch_items_in_tx(conn, [h for h, _, _ in deduped])
            plans: list[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]] = []
            for hash_key, category, save_path in deduped:
                item = current_map.get(hash_key)
                if item is None or item.status != TaskStatus.classifying:
                    continue
                if item.classifying_from_error:
                    fields: dict[str, Any] = {
                        "status": TaskStatus.error,
                        "category": category,
                        "save_path": save_path,
                        "category_locked": False,
                        "classifying_from_error": False,
                    }
                else:
                    fields = {
                        "status": TaskStatus.pending,
                        "progress": 0.0,
                        "torrent_state": None,
                        "error_msg": None,
                        "category": category,
                        "save_path": save_path,
                        "category_locked": False,
                        "classifying_from_error": False,
                    }
                new_item = _validated_update(item, fields)
                if new_item is None:
                    continue
                plans.append((hash_key, new_item, fields, {TaskStatus.classifying}, False))
            return await self._execute_plans_in_tx(conn, plans)

    async def fail_classifying_many(
        self,
        hashes: Iterable[str],
        error_msg: str,
    ) -> List[MagnetItem]:
        """单写事务原子回滚分类失败：classifying_from_error=1 恢复 error 及原进度/状态/错误。"""
        await self.ensure_schema()
        unique = list(dict.fromkeys(hashes))
        if not unique:
            return []
        async with self._db.write_tx() as conn:
            current_map = await self._fetch_items_in_tx(conn, unique)
            plans: list[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]] = []
            for hash_key in unique:
                item = current_map.get(hash_key)
                if item is None or item.status != TaskStatus.classifying:
                    continue
                if item.classifying_from_error:
                    fields: dict[str, Any] = {
                        "status": TaskStatus.error,
                        "error_msg": item.error_msg or error_msg,
                        "classifying_from_error": False,
                    }
                else:
                    fields = {
                        "status": TaskStatus.pending,
                        "error_msg": error_msg,
                        "classifying_from_error": False,
                    }
                new_item = _validated_update(item, fields)
                if new_item is None:
                    continue
                plans.append((hash_key, new_item, fields, {TaskStatus.classifying}, False))
            return await self._execute_plans_in_tx(conn, plans)

    async def recover_interrupted_classifying(
        self,
        limit: int = 1000,
    ) -> tuple[List[MagnetItem], int]:
        """启动恢复单写事务：按 classifying_from_error 将僵尸 classifying 原子还原为 error 或 pending。"""
        await self.ensure_schema()
        if limit <= 0:
            return [], 0
        async with self._db.write_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM magnet_items WHERE status = :status "
                            "ORDER BY name COLLATE NOCASE ASC LIMIT :limit"
                        ),
                        {"status": TaskStatus.classifying.value, "limit": int(limit)},
                    )
                )
                .mappings()
                .fetchall()
            )
            if not rows:
                return [], 0
            plans: list[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]] = []
            for row in rows:
                item = self._row_to_item(row)
                if item is None or item.status != TaskStatus.classifying:
                    continue
                if item.classifying_from_error:
                    fields: dict[str, Any] = {
                        "status": TaskStatus.error,
                        "classifying_from_error": False,
                    }
                else:
                    fields = {
                        "status": TaskStatus.pending,
                        "error_msg": None,
                        "classifying_from_error": False,
                    }
                new_item = _validated_update(item, fields)
                if new_item is None:
                    continue
                plans.append((item.hash, new_item, fields, {TaskStatus.classifying}, False))
            updated = await self._execute_plans_in_tx(conn, plans)
            return updated, len(rows)

    async def update_many(
        self,
        updates: Sequence[tuple[str, dict[str, Any]]],
        *,
        expected_statuses: set[TaskStatus] | None = None,
        exclude_category_locked: bool = False,
    ) -> List[MagnetItem]:
        """单事务批量校验并更新多条记录，彻底消除逐条 WAL 写放大。"""
        await self.ensure_schema()
        if not updates:
            return []
        if expected_statuses is not None and not expected_statuses:
            return []
        known = MagnetItem.model_fields
        hashes = list(dict.fromkeys(h for h, _ in updates))
        async with self._db.write_tx() as conn:
            current_map = await self._fetch_items_in_tx(conn, hashes)
            plans: list[tuple[str, MagnetItem, dict[str, Any], set[TaskStatus] | None, bool]] = []
            for hash_key, fields in updates:
                if any(k not in known or k in {"hash", "version"} for k in fields):
                    continue
                item = current_map.get(hash_key)
                if item is None:
                    continue
                if expected_statuses is not None and item.status not in expected_statuses:
                    continue
                if exclude_category_locked and item.category_locked:
                    continue
                effective_fields = dict(fields)
                if (
                    item.classifying_from_error
                    and "status" in effective_fields
                    and effective_fields["status"] != TaskStatus.classifying
                    and "classifying_from_error" not in effective_fields
                ):
                    effective_fields["classifying_from_error"] = False
                new_item = _validated_update(item, effective_fields)
                if new_item is None:
                    continue
                current_map[hash_key] = new_item
                plans.append(
                    (
                        hash_key,
                        new_item,
                        effective_fields,
                        expected_statuses,
                        exclude_category_locked,
                    )
                )
            return await self._execute_plans_in_tx(conn, plans)

    async def remove(self, hash_key: str) -> bool:
        await self.ensure_schema()
        async with self._db.write_tx() as conn:
            result = await conn.execute(
                text("DELETE FROM magnet_items WHERE hash = :hash"),
                {"hash": hash_key},
            )
            return (result.rowcount or 0) > 0

    async def clear(self) -> int:
        await self.ensure_schema()
        async with self._db.write_tx() as conn:
            count = int(
                (await conn.execute(text("SELECT COUNT(*) FROM magnet_items"))).scalar() or 0
            )
            await conn.execute(text("DELETE FROM magnet_items"))
        return count

    # ── 读与分页接口 ─────────────────────────

    async def get(self, hash_key: str) -> Optional[MagnetItem]:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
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
        return self._row_to_item(row)

    async def get_many(self, hashes: Iterable[str]) -> Dict[str, MagnetItem]:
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
                rows = (
                    (
                        await conn.execute(
                            text(f"SELECT * FROM magnet_items WHERE hash IN ({placeholders})"),
                            params,
                        )
                    )
                    .mappings()
                    .fetchall()
                )
                for row in rows:
                    item = self._row_to_item(row)
                    if item is not None:
                        found[item.hash] = item
        return found

    async def list(
        self,
        category: Optional[str] = None,
        status: Optional[str | list[str] | set[str]] = None,
        limit: int = 20,
    ) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit <= 0:
            return []
        conditions: list[str] = []
        params: dict[str, Any] = {"limit": int(limit)}
        if category:
            conditions.append("category = :category")
            params["category"] = category
        if status and status != "all":
            if isinstance(status, (list, set, frozenset, tuple)):
                if not status:
                    return []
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
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def search(self, query: str, limit: Optional[int] = None) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit is not None and limit <= 0:
            return []
        if "\x00" in query:
            return []
        q_clean = query.strip()
        effective = q_clean if q_clean else query
        params: dict[str, Any] = {}
        if len(effective) >= 3:
            sql = (
                "SELECT * FROM magnet_items "
                "WHERE rowid IN (SELECT rowid FROM magnet_items_fts WHERE magnet_items_fts MATCH :q_fts)"
            )
            params["q_fts"] = _fts_phrase(effective, column="name")
        else:
            sql = "SELECT * FROM magnet_items WHERE LOWER(name) LIKE LOWER(:q) ESCAPE '\\'"
            params["q"] = f"%{_escape_like(effective)}%"
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = int(limit)
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def recent(self, limit: int = 10) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit <= 0:
            return []
        async with self._db.read_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM magnet_items "
                            "ORDER BY created_at DESC, updated_at DESC, hash DESC LIMIT :limit"
                        ),
                        {"limit": int(limit)},
                    )
                )
                .mappings()
                .fetchall()
            )
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def list_for_sync(
        self, after_hash: Optional[str] = None, limit: int = 500
    ) -> List[MagnetItem]:
        await self.ensure_schema()
        if limit <= 0:
            return []
        status_list = ", ".join(f"'{status}'" for status in SYNC_ACTIVE_STATUSES)
        where = f"status IN ({status_list})"
        params: dict[str, Any] = {"limit": int(limit)}
        if after_hash:
            where += " AND hash > :after_hash"
            params["after_hash"] = after_hash
        sql = _SYNC_PAGE_SQL.format(where=where)
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [item for r in rows if (item := self._row_to_item(r)) is not None]

    async def _prepare_aggregate_cache(self, conn: Any) -> tuple[int, int, Any, int | None]:
        """校验统计缓存新鲜度（write_generation + cache_epoch + 弱引用连接 PRAGMA data_version 双重保鲜）。"""
        gen = self._db.write_generation
        if self._cache_gen != gen:
            self._by_status_cache = None
            self._by_category_cache = None
            self._status_conn_dv.clear()
            self._category_conn_dv.clear()
            self._cache_gen = gen
            self._cache_epoch += 1

        if self._db.is_memory:
            return gen, self._cache_epoch, None, None

        dv = int((await conn.exec_driver_sql("PRAGMA data_version")).scalar() or 0)
        sync_conn = getattr(conn, "_proxied", conn)
        dbapi_conn = getattr(sync_conn, "_dbapi_connection", sync_conn)
        conn_key = getattr(dbapi_conn, "_connection_record", None) or getattr(
            dbapi_conn, "driver_connection", dbapi_conn
        )
        try:
            prev_st = self._status_conn_dv.get(conn_key)
            prev_cat = self._category_conn_dv.get(conn_key)
        except TypeError:
            conn_key = None
            prev_st = None
            prev_cat = None
        if (prev_st is not None and prev_st != dv) or (prev_cat is not None and prev_cat != dv):
            self._by_status_cache = None
            self._by_category_cache = None
            self._status_conn_dv.clear()
            self._category_conn_dv.clear()
            self._cache_epoch += 1
        return gen, self._cache_epoch, conn_key, dv

    async def _get_by_status(
        self, conn: Any, *, state: tuple[int, int, Any, int | None] | None = None
    ) -> dict[str, int]:
        gen, epoch, conn_key, dv = (
            state if state is not None else await self._prepare_aggregate_cache(conn)
        )
        if (
            self._by_status_cache is not None
            and self._cache_gen == gen
            and self._cache_epoch == epoch
            and (conn_key is None or self._status_conn_dv.get(conn_key) == dv)
        ):
            return dict(self._by_status_cache)
        st_rows = (
            (
                await conn.execute(
                    text("SELECT status, COUNT(*) AS cnt FROM magnet_items GROUP BY status")
                )
            )
            .mappings()
            .fetchall()
        )
        by_status = {str(row["status"]): int(row["cnt"]) for row in st_rows}
        if (
            self._db.write_generation == gen
            and self._cache_gen == gen
            and self._cache_epoch == epoch
        ):
            self._by_status_cache = by_status
            if conn_key is not None and dv is not None:
                try:
                    self._status_conn_dv[conn_key] = dv
                except TypeError:
                    pass
        return dict(by_status)

    async def _get_by_category(
        self, conn: Any, *, state: tuple[int, int, Any, int | None] | None = None
    ) -> dict[str, int]:
        gen, epoch, conn_key, dv = (
            state if state is not None else await self._prepare_aggregate_cache(conn)
        )
        if (
            self._by_category_cache is not None
            and self._cache_gen == gen
            and self._cache_epoch == epoch
            and (conn_key is None or self._category_conn_dv.get(conn_key) == dv)
        ):
            return dict(self._by_category_cache)
        cat_rows = (
            (
                await conn.execute(
                    text("SELECT category, COUNT(*) AS cnt FROM magnet_items GROUP BY category")
                )
            )
            .mappings()
            .fetchall()
        )
        by_category: dict[str, int] = {}
        for row in cat_rows:
            raw_cat = row["category"]
            cat = raw_cat if raw_cat else "未分类"
            by_category[cat] = by_category.get(cat, 0) + int(row["cnt"])
        if (
            self._db.write_generation == gen
            and self._cache_gen == gen
            and self._cache_epoch == epoch
        ):
            self._by_category_cache = by_category
            if conn_key is not None and dv is not None:
                try:
                    self._category_conn_dv[conn_key] = dv
                except TypeError:
                    pass
        return dict(by_category)

    async def count(self) -> int:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            by_status = await self._get_by_status(conn)
        return sum(by_status.values())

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
        await self.ensure_schema()
        if order not in {"name", "newest"}:
            raise ValueError(f"不支持的排序方式: {order}")
        decoded_cursor = decode_items_cursor(cursor, order) if cursor is not None else None
        match_none, include_statuses, unknown_only = _resolve_status_filter(
            status=status,
            status_bucket=status_bucket,
        )
        async with self._db.read_tx() as conn:
            cache_state = await self._prepare_aggregate_cache(conn)
            by_status = await self._get_by_status(conn, state=cache_state)
            counts = bucket_counts_from_by_status(by_status)
            if match_none:
                return 0, [], None, counts

            base_conditions, base_params = self._build_advanced_filter_where(
                category=category,
                include_statuses=include_statuses,
                unknown_only=unknown_only,
                q=q,
            )
            has_cat = bool(category and category != "all")
            has_q = bool((q or "").strip())
            # 仅状态/无过滤复用 by_status 缓存；仅单分类过滤复用 by_category 缓存，省掉全表/大索引 COUNT(*)
            if not has_cat and not has_q:
                if unknown_only:
                    total = counts["unknown"]
                elif include_statuses is None:
                    total = counts["all"]
                else:
                    total = sum(by_status.get(st, 0) for st in include_statuses)
            elif (
                has_cat
                and category != "未分类"
                and not has_q
                and include_statuses is None
                and not unknown_only
            ):
                by_category = await self._get_by_category(conn, state=cache_state)
                total = by_category.get(category or "", 0)
            else:
                base_where = "WHERE " + " AND ".join(base_conditions) if base_conditions else ""
                total = int(
                    (
                        await conn.execute(
                            text(f"SELECT COUNT(*) FROM magnet_items {base_where}"), base_params
                        )
                    ).scalar()
                    or 0
                )

            if limit <= 0:
                return total, [], None, counts

            safe_offset = max(0, int(offset))
            # 多状态 IN (...) + newest：拆分为每状态独立命中复合索引的 UNION ALL，避免扫描 50k 行
            use_status_union = (
                order == "newest"
                and include_statuses is not None
                and 2 <= len(include_statuses) <= 4
                and not unknown_only
                and not (q or "").strip()
                and (decoded_cursor is not None or safe_offset <= 2000)
            )
            if use_status_union and include_statuses is not None:
                union_params: dict[str, Any] = {
                    "limit_plus_one": int(limit) + 1,
                    "branch_limit": (int(limit) + 1)
                    if decoded_cursor is not None
                    else (safe_offset + int(limit) + 1),
                }
                shared_conds: list[str] = []
                if category and category != "all":
                    shared_conds.append("category = :category")
                    union_params["category"] = category
                if decoded_cursor is not None:
                    shared_conds.append("(created_at, updated_at, hash) < (:cur_c, :cur_u, :cur_h)")
                    union_params["cur_c"] = decoded_cursor["c"]
                    union_params["cur_u"] = decoded_cursor["u"]
                    union_params["cur_h"] = decoded_cursor["h"]
                branches: list[str] = []
                for idx, st in enumerate(sorted(include_statuses)):
                    k = f"st_{idx}"
                    union_params[k] = st
                    conds = [*shared_conds, f"status = :{k}"]
                    branches.append(
                        "SELECT * FROM (SELECT * FROM magnet_items WHERE "
                        + " AND ".join(conds)
                        + " ORDER BY created_at DESC, updated_at DESC, hash DESC LIMIT :branch_limit)"
                    )
                order_by = "ORDER BY created_at DESC, updated_at DESC, hash DESC"
                if decoded_cursor is not None:
                    page_sql = (
                        f"SELECT * FROM ({' UNION ALL '.join(branches)}) "
                        f"{order_by} LIMIT :limit_plus_one"
                    )
                else:
                    union_params["offset"] = safe_offset
                    page_sql = (
                        f"SELECT * FROM ({' UNION ALL '.join(branches)}) "
                        f"{order_by} LIMIT :limit_plus_one OFFSET :offset"
                    )
                rows = (await conn.execute(text(page_sql), union_params)).mappings().fetchall()
            else:
                page_conditions = list(base_conditions)
                page_params = dict(base_params)
                page_params["limit_plus_one"] = int(limit) + 1
                if order == "newest":
                    order_by = "ORDER BY created_at DESC, updated_at DESC, hash DESC"
                    if decoded_cursor is not None:
                        page_conditions.append(
                            "(created_at, updated_at, hash) < (:cur_c, :cur_u, :cur_h)"
                        )
                        page_params["cur_c"] = decoded_cursor["c"]
                        page_params["cur_u"] = decoded_cursor["u"]
                        page_params["cur_h"] = decoded_cursor["h"]
                else:
                    order_by = "ORDER BY name COLLATE NOCASE ASC, hash ASC"
                    if decoded_cursor is not None:
                        page_conditions.append(
                            "name COLLATE NOCASE >= :cur_n "
                            "AND (name COLLATE NOCASE, hash) > (CAST(:cur_n AS TEXT) COLLATE NOCASE, :cur_h)"
                        )
                        page_params["cur_n"] = decoded_cursor["n"]
                        page_params["cur_h"] = decoded_cursor["h"]

                page_where = "WHERE " + " AND ".join(page_conditions) if page_conditions else ""
                if decoded_cursor is not None:
                    page_sql = (
                        f"SELECT * FROM magnet_items {page_where} {order_by} LIMIT :limit_plus_one"
                    )
                else:
                    page_params["offset"] = safe_offset
                    page_sql = (
                        f"SELECT * FROM magnet_items {page_where} {order_by} "
                        "LIMIT :limit_plus_one OFFSET :offset"
                    )
                rows = (await conn.execute(text(page_sql), page_params)).mappings().fetchall()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        paired = [(r, item) for r in page_rows if (item := self._row_to_item(r)) is not None]
        items = [item for _, item in paired]
        if has_more and page_rows:
            boundary_row = page_rows[-1]
            if paired and paired[-1][0] is boundary_row:
                last_row, last_item = paired[-1]
                raw_c = last_row.get("created_at")
                raw_u = last_row.get("updated_at")
                next_cursor = encode_items_cursor(
                    order,
                    last_item,
                    created_at_raw=raw_c if isinstance(raw_c, str) else "",
                    updated_at_raw=raw_u if isinstance(raw_u, str) else "",
                )
            else:
                next_cursor = _encode_row_cursor(order, boundary_row)
        else:
            next_cursor = None
        return total, items, next_cursor, counts

    async def query_filtered_hashes(
        self,
        *,
        category: Optional[str] = None,
        status_bucket: Optional[str] = None,
        q: Optional[str] = None,
        allowed_statuses: Optional[set[str]] = None,
        exclude_category_locked: bool = False,
        after_hash: Optional[str] = None,
        limit: int = 500,
        include_total: bool = True,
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
            exclude_category_locked=exclude_category_locked,
        )
        base_where = "WHERE " + " AND ".join(base_conditions) if base_conditions else ""
        page_conditions = list(base_conditions)
        page_params = dict(base_params)
        if after_hash is not None:
            page_conditions.append("hash > :after_hash")
            page_params["after_hash"] = after_hash
        page_where = "WHERE " + " AND ".join(page_conditions) if page_conditions else ""
        async with self._db.read_tx() as conn:
            total = 0
            if include_total:
                total = int(
                    (
                        await conn.execute(
                            text(f"SELECT COUNT(*) FROM magnet_items {base_where}"), base_params
                        )
                    ).scalar()
                    or 0
                )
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

    async def page_after_hash(
        self, after_hash: Optional[str] = None, limit: int = 500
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
        if not rows:
            return [], None, 0
        items = [item for r in rows if (item := self._row_to_item(r)) is not None]
        next_cursor = str(rows[-1]["hash"])
        return items, next_cursor, len(rows)

    async def stats(self) -> StoreStats:
        await self.ensure_schema()
        s = StoreStats()
        async with self._db.read_tx() as conn:
            cache_state = await self._prepare_aggregate_cache(conn)
            s.by_category = await self._get_by_category(conn, state=cache_state)
            s.by_status = await self._get_by_status(conn, state=cache_state)
            s.total = sum(s.by_status.values())
            s.pending_count = s.by_status.get(TaskStatus.pending.value, 0)
        return s

    async def category_exists(self, category: str) -> bool:
        """索引存在性探测（O(log N)，替代为校验分类而全表 GROUP BY stats()）。"""
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            val = (
                await conn.execute(
                    text("SELECT 1 FROM magnet_items WHERE category = :c LIMIT 1"),
                    {"c": category},
                )
            ).scalar()
        return val is not None

    async def distinct_categories(self) -> List[str]:
        """复用已保鲜的 category 聚合缓存，零重复全索引扫描。"""
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            by_category = await self._get_by_category(conn)
        return [cat for cat in by_category if cat != "未分类"]

    async def dispose(self) -> None:
        await self.close()


class InMemoryItemStore(SQLiteItemStore):
    """零线程内存 SQLite 存储（用于测试与 ``STORE_BACKEND=memory``）。"""

    def __init__(self) -> None:
        super().__init__(":memory:")


FakeStore = InMemoryItemStore
