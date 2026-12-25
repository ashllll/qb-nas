"""统一 SQLite 异步引擎封装（SQLAlchemy 2.x Core Async + aiosqlite）。

设计要点：
- 全进程共享单一 ``SQLiteDatabase`` 实例，由 ``assembly.build_runtime()`` 同步构造并注入
  ``SQLiteItemStore``、``JobStore`` 与 ``Aria2BridgeClient``；仅由拥有者在 ``AppRuntime.stop()``
  统一调用 ``await db.dispose()``，杜绝配置热替换误销毁共享连接池。
- 严格遵循 SQLAlchemy 2.x 官方 SQLite 事务模式：
  - ``connect`` 钩子设 ``isolation_level = None`` 并以显式关闭游标下发连接级 PRAGMA
    （``busy_timeout=5000``、``foreign_keys=ON``、``synchronous=NORMAL``）；
  - ``begin`` 钩子读取 ``conn.get_execution_options().get("sqlite_tx", "DEFERRED")``，
    发出真实 ``BEGIN DEFERRED`` / ``BEGIN IMMEDIATE``，杜绝静默 autocommit；
  - 写入经进程内 ``asyncio.Lock`` + ``BEGIN IMMEDIATE`` 串行化，``:memory:``（``StaticPool``）
    读写共享该锁防止单连接嵌套事务；
  - 库级 ``PRAGMA journal_mode=WAL`` 在幂等 ``ensure_initialized()`` 中仅执行一次。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool, StaticPool

log = logging.getLogger(__name__)

_VALID_TX_MODES = frozenset({"DEFERRED", "IMMEDIATE", "EXCLUSIVE"})


def _sqlite_url(db_path: str | Path, *, async_driver: bool) -> tuple[str, bool]:
    raw = str(db_path)
    if raw == ":memory:":
        scheme = "sqlite+aiosqlite" if async_driver else "sqlite"
        return f"{scheme}:///:memory:", True
    resolved = Path(raw)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    # SQLAlchemy 在 Windows 与 POSIX 均使用正斜杠拼接 sqlite:///C:/... 或 sqlite:////abs/...
    posix_path = resolved.resolve().as_posix()
    scheme = "sqlite+aiosqlite" if async_driver else "sqlite"
    if posix_path.startswith("/"):
        return f"{scheme}:///{posix_path}", False
    return f"{scheme}:///{posix_path}", False


def _attach_sqlite_listeners(sync_engine: Engine) -> None:
    """挂载官方 connect + begin 钩子：关闭隐式事务、下发连接 PRAGMA、控制 BEGIN 模式。"""

    @event.listens_for(sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()

    @event.listens_for(sync_engine, "begin")
    def _on_begin(conn: Any) -> None:
        opts = conn.get_execution_options()
        if opts.get("isolation_level") == "AUTOCOMMIT" or opts.get("sqlite_tx") == "NONE":
            return
        mode = str(opts.get("sqlite_tx", "DEFERRED")).upper()
        if mode not in _VALID_TX_MODES:
            mode = "DEFERRED"
        conn.exec_driver_sql(f"BEGIN {mode}")


class SQLiteDatabase:
    """单点装配共享的 SQLite 数据库引擎容器（支持原生 async 与遗留 sync 路径）。"""

    def __init__(self, db_path: str | Path = "data/magnet_items.db") -> None:
        self.db_path = str(db_path)
        self._is_memory = self.db_path == ":memory:"
        self._async_url, _ = _sqlite_url(db_path, async_driver=True)
        self._sync_url, _ = _sqlite_url(db_path, async_driver=False)

        self._async_engine: AsyncEngine | None = None
        self._async_loop: asyncio.AbstractEventLoop | None = None
        self._sync_engine: Engine | None = None

        self._init_lock = threading.Lock()
        self._sync_write_lock = threading.RLock()
        self._async_write_lock: asyncio.Lock | None = None
        self._async_init_lock: asyncio.Lock | None = None
        self._wal_configured = False
        self._sync_initialized_schemas: set[str] = set()
        self._async_initialized_schemas: set[str] = set()

    @property
    def is_memory(self) -> bool:
        return self._is_memory

    def _get_async_locks(self) -> tuple[asyncio.Lock, asyncio.Lock]:
        loop = asyncio.get_running_loop()
        if self._async_loop is not loop:
            # 事件循环切换（例如多个独立 asyncio.run 测试用例）时重建绑定的引擎与锁
            old_engine = self._async_engine
            self._async_engine = None
            self._async_loop = loop
            self._async_write_lock = asyncio.Lock()
            self._async_init_lock = asyncio.Lock()
            if self._is_memory:
                self._async_initialized_schemas.clear()
            if old_engine is not None:
                try:
                    old_engine.sync_engine.dispose()
                except Exception:
                    pass
        assert self._async_write_lock is not None
        assert self._async_init_lock is not None
        return self._async_write_lock, self._async_init_lock

    def get_async_engine(self) -> AsyncEngine:
        self._get_async_locks()
        if self._async_engine is None:
            if self._is_memory:
                engine = create_async_engine(
                    self._async_url,
                    poolclass=StaticPool,
                    connect_args={"check_same_thread": False},
                )
            else:
                engine = create_async_engine(
                    self._async_url,
                    poolclass=AsyncAdaptedQueuePool,
                    pool_size=4,
                    max_overflow=4,
                    connect_args={"timeout": 30},
                )
            _attach_sqlite_listeners(engine.sync_engine)
            self._async_engine = engine
        return self._async_engine

    def get_sync_engine(self) -> Engine:
        with self._init_lock:
            if self._sync_engine is None:
                if self._is_memory:
                    engine = create_engine(
                        self._sync_url,
                        poolclass=StaticPool,
                        connect_args={"check_same_thread": False},
                    )
                else:
                    # 文件库同步路径使用 NullPool：执行完立即归还 OS 句柄，
                    # 避免 Windows TemporaryDirectory 测试中因未显式 close 触发 WinError 32。
                    engine = create_engine(
                        self._sync_url,
                        poolclass=NullPool,
                        connect_args={"timeout": 30},
                    )
                _attach_sqlite_listeners(engine)
                self._sync_engine = engine
            return self._sync_engine

    async def ensure_initialized(self) -> None:
        """幂等初始化：文件库一次性开启 WAL 模式，不重复在每次查询发 PRAGMA journal_mode=WAL。"""
        if self._wal_configured or self._is_memory:
            self._wal_configured = True
            return
        write_lock, init_lock = self._get_async_locks()
        async with init_lock:
            if self._wal_configured:
                return
            engine = self.get_async_engine()
            async with write_lock:
                async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                    await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            self._wal_configured = True

    def ensure_initialized_sync(self) -> None:
        """同步路径幂等初始化 WAL（仅首次执行一次）。"""
        if self._wal_configured or self._is_memory:
            self._wal_configured = True
            return
        with self._sync_write_lock:
            if self._wal_configured:
                return
            engine = self.get_sync_engine()
            with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
                conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            self._wal_configured = True

    def mark_schema_initialized(self, name: str, *, mode: str = "both") -> None:
        """记录 schema 已初始化；:memory: 模式下 sync/async 引擎独立，严格隔离各自标记。"""
        if not self._is_memory or mode == "both":
            self._sync_initialized_schemas.add(name)
            self._async_initialized_schemas.add(name)
        elif mode == "sync":
            self._sync_initialized_schemas.add(name)
        elif mode == "async":
            self._async_initialized_schemas.add(name)
        else:
            raise ValueError(f"未知 schema 模式: {mode}")

    def is_schema_initialized(self, name: str, *, mode: str = "async") -> bool:
        if mode == "sync":
            return name in self._sync_initialized_schemas
        return name in self._async_initialized_schemas

    @asynccontextmanager
    async def read_tx(self) -> AsyncIterator[AsyncConnection]:
        """异步只读事务（BEGIN DEFERRED）；:memory: 单连接模式下复用写锁防嵌套事务。"""
        await self.ensure_initialized()
        engine = self.get_async_engine()
        write_lock, _ = self._get_async_locks()
        if self._is_memory:
            async with write_lock:
                async with engine.execution_options(sqlite_tx="DEFERRED").begin() as conn:
                    yield conn
        else:
            async with engine.execution_options(sqlite_tx="DEFERRED").begin() as conn:
                yield conn

    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[AsyncConnection]:
        """异步写事务（进程内写锁 + BEGIN IMMEDIATE），彻底消除多协程 SQLITE_BUSY 争用。"""
        await self.ensure_initialized()
        engine = self.get_async_engine()
        write_lock, _ = self._get_async_locks()
        async with write_lock:
            async with engine.execution_options(sqlite_tx="IMMEDIATE").begin() as conn:
                yield conn

    @contextmanager
    def sync_read_tx(self) -> Iterator[Any]:
        """同步只读事务（供遗留同步单测路径调用）。"""
        self.ensure_initialized_sync()
        engine = self.get_sync_engine()
        if self._is_memory:
            with self._sync_write_lock:
                with engine.execution_options(sqlite_tx="DEFERRED").begin() as conn:
                    yield conn
        else:
            with engine.execution_options(sqlite_tx="DEFERRED").begin() as conn:
                yield conn

    @contextmanager
    def sync_write_tx(self) -> Iterator[Any]:
        """同步写事务（线程写锁 + BEGIN IMMEDIATE）。"""
        self.ensure_initialized_sync()
        engine = self.get_sync_engine()
        with self._sync_write_lock:
            with engine.execution_options(sqlite_tx="IMMEDIATE").begin() as conn:
                yield conn

    async def dispose(self) -> None:
        """仅由引擎拥有者（如 AppRuntime.stop）调用，释放全部连接池资源。"""
        engine = self._async_engine
        self._async_engine = None
        self._async_loop = None
        if self._is_memory:
            self._async_initialized_schemas.clear()
        if engine is not None:
            await engine.dispose()
        self.dispose_sync()

    def dispose_sync(self) -> None:
        with self._init_lock:
            engine = self._sync_engine
            self._sync_engine = None
            if self._is_memory:
                self._sync_initialized_schemas.clear()
        if engine is not None:
            engine.dispose()
