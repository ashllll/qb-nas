"""统一 SQLite 异步引擎封装（文件库 SQLAlchemy 2.x Core Async + aiosqlite；内存库零线程直连）。

设计要点：
- 全进程共享单一 ``SQLiteDatabase`` 实例，由 ``assembly.build_runtime()`` 构造并注入
  ``SQLiteItemStore``、``JobStore`` 与 ``Aria2BridgeClient``；仅由拥有者在 ``AppRuntime.stop()``
  统一调用 ``await db.dispose()``，杜绝配置热替换误销毁共享连接池。
- 文件库走 ``sqlite+aiosqlite`` 连接池 + 官方 ``connect``/``begin`` 钩子：
  ``busy_timeout=5000``、``foreign_keys=ON``、``synchronous=NORMAL``、``temp_store=MEMORY``、
  ``cache_size=-32000``、``mmap_size=268435456``；``journal_mode=WAL`` 仅初始化一次。
- ``:memory:`` 库直连标准库 ``sqlite3``（零后台线程、零泄漏、跨事件循环保留数据），
  与生产文件库共享 100% 一致的 SQLite 引擎、FTS5、索引与触发器语义。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

log = logging.getLogger(__name__)

_VALID_TX_MODES = frozenset({"DEFERRED", "IMMEDIATE", "EXCLUSIVE"})


def _sqlite_async_url(db_path: str | Path) -> tuple[str, bool]:
    raw = str(db_path)
    if raw == ":memory:":
        return "sqlite+aiosqlite:///:memory:", True
    resolved = Path(raw)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    posix_path = resolved.resolve().as_posix()
    return f"sqlite+aiosqlite:///{posix_path}", False


def _stop_aiosqlite_connection_sync(aio_conn: Any) -> None:
    """Best-effort synchronous shutdown for an aiosqlite Connection whose loop died.

    Never calls raw_conn.close() from the caller thread while the worker thread is alive;
    instead enqueues close() inside the worker thread and waits up to 2.0s for clean exit.
    """
    thread = getattr(aio_conn, "_thread", None)
    tx = getattr(aio_conn, "_tx", None)
    raw_conn = getattr(aio_conn, "_connection", None)
    if raw_conn is None and (thread is None or not thread.is_alive()):
        return

    if hasattr(aio_conn, "_running"):
        aio_conn._running = False

    def _close_and_stop() -> Any:
        from aiosqlite.core import _STOP_RUNNING_SENTINEL  # type: ignore[attr-defined]

        conn_in_worker = getattr(aio_conn, "_connection", None)
        if conn_in_worker is not None:
            try:
                conn_in_worker.close()
            except Exception:
                pass
            try:
                aio_conn._connection = None
            except Exception:
                pass
        return _STOP_RUNNING_SENTINEL

    if tx is not None and thread is not None and thread.is_alive():
        try:
            tx.put_nowait((None, _close_and_stop))
        except Exception:
            pass
        thread.join(timeout=2.0)

    if thread is None or not thread.is_alive():
        leftover = getattr(aio_conn, "_connection", None)
        if leftover is not None:
            try:
                leftover.close()
            except Exception:
                pass
            try:
                aio_conn._connection = None
            except Exception:
                pass


def _cleanup_aiosqlite_set(live_conns: set[Any], lock: threading.Lock) -> None:
    """Finalize callback: close any aiosqlite connections left open when SQLiteDatabase is GC'd."""
    with lock:
        pending = list(live_conns)
        live_conns.clear()
    for aio_conn in pending:
        try:
            _stop_aiosqlite_connection_sync(aio_conn)
        except Exception:
            pass


def _attach_sqlite_listeners(
    sync_engine: Engine,
    live_conns: set[Any] | None = None,
    lock: threading.Lock | None = None,
) -> None:
    """挂载官方 connect + begin 钩子：关闭隐式事务、下发高性能 PRAGMA、控制 BEGIN 模式。"""

    def _discard(dbapi_connection: Any) -> None:
        if live_conns is None or dbapi_connection is None:
            return
        raw_aio = getattr(dbapi_connection, "_connection", None)
        if raw_aio is None:
            return
        if lock is not None:
            with lock:
                live_conns.discard(raw_aio)
        else:
            live_conns.discard(raw_aio)

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        if live_conns is not None:
            raw_aio = getattr(dbapi_connection, "_connection", None)
            if raw_aio is not None:
                if lock is not None:
                    with lock:
                        live_conns.add(raw_aio)
                else:
                    live_conns.add(raw_aio)
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-32000")
            cursor.execute("PRAGMA mmap_size=268435456")
        finally:
            cursor.close()

    @event.listens_for(sync_engine, "close")
    def _on_close(dbapi_connection: Any, _connection_record: Any) -> None:
        _discard(dbapi_connection)

    @event.listens_for(sync_engine, "close_detached")
    def _on_close_detached(dbapi_connection: Any) -> None:
        _discard(dbapi_connection)

    @event.listens_for(sync_engine, "invalidate")
    def _on_invalidate(dbapi_connection: Any, _connection_record: Any, _exception: Any) -> None:
        _discard(dbapi_connection)

    @event.listens_for(sync_engine, "soft_invalidate")
    def _on_soft_invalidate(
        dbapi_connection: Any, _connection_record: Any, _exception: Any
    ) -> None:
        _discard(dbapi_connection)

    @event.listens_for(sync_engine, "handle_error")
    def _on_handle_error(exception_context: Any) -> None:
        if getattr(exception_context, "is_disconnect", False):
            sa_conn = getattr(exception_context, "connection", None)
            dbapi_conn = getattr(
                getattr(sa_conn, "_dbapi_connection", None), "dbapi_connection", None
            )
            _discard(dbapi_conn if dbapi_conn is not None else sa_conn)

    @event.listens_for(sync_engine, "begin")
    def _on_begin(conn: Any) -> None:
        opts = conn.get_execution_options()
        if opts.get("isolation_level") == "AUTOCOMMIT" or opts.get("sqlite_tx") == "NONE":
            return
        mode = str(opts.get("sqlite_tx", "DEFERRED")).upper()
        if mode not in _VALID_TX_MODES:
            mode = "DEFERRED"
        conn.exec_driver_sql(f"BEGIN {mode}")


class _MemoryMappings:
    """兼容 SQLAlchemy MappingResult（每行支持 dict/.get() 访问）。"""

    __slots__ = ("_rows",)

    def __init__(self, rows: list[sqlite3.Row]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]

    def fetchone(self) -> dict[str, Any] | None:
        return dict(self._rows[0]) if self._rows else None


class _MemoryResult:
    """兼容 SQLAlchemy AsyncResult 的轻量内存游标结果包装。"""

    __slots__ = ("_rows", "rowcount")

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self.rowcount = cursor.rowcount
        self._rows: list[sqlite3.Row] = cursor.fetchall() if cursor.description is not None else []

    def mappings(self) -> _MemoryMappings:
        return _MemoryMappings(self._rows)

    def fetchall(self) -> list[sqlite3.Row]:
        return self._rows

    def fetchone(self) -> sqlite3.Row | None:
        return self._rows[0] if self._rows else None

    def scalar(self) -> Any:
        return self._rows[0][0] if self._rows else None


class _MemoryAsyncConn:
    """零线程 `:memory:` SQLite 异步连接适配器（API 与 SQLAlchemy AsyncConnection 对齐）。"""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    async def execute(self, statement: Any, parameters: Any = None) -> _MemoryResult:
        sql = statement.text if hasattr(statement, "text") else str(statement)
        cur = self._conn.cursor()
        try:
            is_batch = (
                isinstance(parameters, list) and (not parameters or isinstance(parameters[0], dict))
            ) or (
                isinstance(parameters, tuple)
                and bool(parameters)
                and isinstance(parameters[0], dict)
            )
            if is_batch:
                if parameters:
                    cur.executemany(sql, parameters)
            elif parameters is not None:
                cur.execute(sql, parameters)
            else:
                cur.execute(sql)
            return _MemoryResult(cur)
        finally:
            cur.close()

    async def exec_driver_sql(self, sql: str, parameters: Any = None) -> _MemoryResult:
        return await self.execute(sql, parameters)


class SQLiteDatabase:
    """单点装配共享的原生异步 SQLite 数据库引擎容器。"""

    def __init__(self, db_path: str | Path = "data/magnet_items.db") -> None:
        self.db_path = str(db_path)
        self._async_url, self._is_memory = _sqlite_async_url(db_path)

        self._async_engine: AsyncEngine | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._mem_conn: sqlite3.Connection | None = None
        self._live_conns_lock = threading.Lock()
        self._live_aiosqlite_conns: set[Any] = set()
        self._finalizer = weakref.finalize(
            self, _cleanup_aiosqlite_set, self._live_aiosqlite_conns, self._live_conns_lock
        )

        self._async_write_lock: asyncio.Lock | None = None
        self._async_init_lock: asyncio.Lock | None = None
        self._wal_configured = False
        self._initialized_schemas: set[str] = set()
        self.write_generation: int = 0

    @property
    def is_memory(self) -> bool:
        return self._is_memory

    def _get_mem_conn(self) -> sqlite3.Connection:
        if self._mem_conn is None:
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            self._mem_conn = conn
        return self._mem_conn

    def _get_async_locks(self) -> tuple[asyncio.Lock, asyncio.Lock]:
        loop = asyncio.get_running_loop()
        if self._async_loop is not loop:
            old_engine = self._async_engine
            with self._live_conns_lock:
                old_conns = list(self._live_aiosqlite_conns)
                self._live_aiosqlite_conns.clear()
            self._async_engine = None
            self._async_loop = loop
            self._async_write_lock = asyncio.Lock()
            self._async_init_lock = asyncio.Lock()
            if old_engine is not None:
                for aio_conn in old_conns:
                    try:
                        _stop_aiosqlite_connection_sync(aio_conn)
                    except Exception:
                        log.debug("关闭跨事件循环遗留 aiosqlite 连接失败", exc_info=True)
                try:
                    old_engine.sync_engine.dispose()
                except Exception:
                    log.debug("释放跨事件循环旧 SQLite 引擎失败", exc_info=True)
        assert self._async_write_lock is not None
        assert self._async_init_lock is not None
        return self._async_write_lock, self._async_init_lock

    def get_async_engine(self) -> AsyncEngine:
        self._get_async_locks()
        if self._async_engine is None:
            engine = create_async_engine(
                self._async_url,
                poolclass=AsyncAdaptedQueuePool,
                pool_size=4,
                max_overflow=4,
                connect_args={"timeout": 30},
            )
            _attach_sqlite_listeners(
                engine.sync_engine, self._live_aiosqlite_conns, self._live_conns_lock
            )
            self._async_engine = engine
        return self._async_engine

    async def ensure_initialized(self) -> None:
        """幂等初始化：文件库一次性开启 WAL 模式，不重复下发 PRAGMA journal_mode=WAL。"""
        if self._wal_configured or self._is_memory:
            self._wal_configured = True
            return
        write_lock, init_lock = self._get_async_locks()
        async with init_lock:
            if self._wal_configured:
                return
            engine = self.get_async_engine()
            for attempt in range(6):
                try:
                    async with write_lock:
                        async with engine.execution_options(
                            isolation_level="AUTOCOMMIT"
                        ).connect() as conn:
                            mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()
                            if str(mode or "").lower() != "wal":
                                await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
                    break
                except Exception as exc:
                    if "locked" not in str(exc).lower() or attempt == 5:
                        raise
                    await asyncio.sleep(0.02 * (attempt + 1))
            self._wal_configured = True

    def mark_schema_initialized(self, name: str, *, mode: str = "async") -> None:
        self._initialized_schemas.add(name)

    def is_schema_initialized(self, name: str, *, mode: str = "async") -> bool:
        return name in self._initialized_schemas

    @asynccontextmanager
    async def _memory_tx(self, mode: str) -> AsyncIterator[_MemoryAsyncConn]:
        write_lock, _ = self._get_async_locks()
        async with write_lock:
            raw = self._get_mem_conn()
            raw.execute(f"BEGIN {mode}")
            try:
                yield _MemoryAsyncConn(raw)
            except BaseException:
                if raw.in_transaction:
                    raw.execute("ROLLBACK")
                raise
            else:
                if raw.in_transaction:
                    raw.execute("COMMIT")

    @asynccontextmanager
    async def read_tx(self) -> AsyncIterator[AsyncConnection | _MemoryAsyncConn]:
        """异步只读事务（BEGIN DEFERRED）。"""
        if self._is_memory:
            async with self._memory_tx("DEFERRED") as conn:
                yield conn
            return
        await self.ensure_initialized()
        engine = self.get_async_engine()
        async with engine.execution_options(sqlite_tx="DEFERRED").begin() as conn:
            yield conn

    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[AsyncConnection | _MemoryAsyncConn]:
        """异步写事务（进程内写锁 + BEGIN IMMEDIATE），彻底消除多协程 SQLITE_BUSY 争用。"""
        if self._is_memory:
            self.write_generation += 1
            try:
                async with self._memory_tx("IMMEDIATE") as conn:
                    yield conn
            finally:
                self.write_generation += 1
            return
        await self.ensure_initialized()
        engine = self.get_async_engine()
        write_lock, _ = self._get_async_locks()
        async with write_lock:
            self.write_generation += 1
            try:
                async with engine.execution_options(sqlite_tx="IMMEDIATE").begin() as conn:
                    yield conn
            finally:
                self.write_generation += 1

    async def dispose(self) -> None:
        """仅由引擎拥有者（如 AppRuntime.stop）调用，释放全部连接资源。"""
        engine = self._async_engine
        self._async_engine = None
        self._async_loop = None
        self._wal_configured = False
        self._initialized_schemas.clear()
        self.write_generation += 1
        if engine is not None:
            await engine.dispose()
        with self._live_conns_lock:
            leftover_conns = list(self._live_aiosqlite_conns)
            self._live_aiosqlite_conns.clear()
        for aio_conn in leftover_conns:
            try:
                _stop_aiosqlite_connection_sync(aio_conn)
            except Exception:
                log.debug("dispose 后兜底关闭 aiosqlite 连接失败", exc_info=True)
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None
