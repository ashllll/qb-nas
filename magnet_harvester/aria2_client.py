"""通过 aria2bridge 把磁力任务送入 fnOS 下载中心（共享原生异步 SQLiteDatabase 引擎）。"""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from sqlalchemy import text

from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.models import TaskStatus
from magnet_harvester.qbit_client.paths import _resolve_relative_save_path, _safe_fs_segment
from magnet_harvester.qbit_client.stats import QBittorrentStats
from magnet_harvester.utils.infohash import normalize_infohash

if TYPE_CHECKING:
    from magnet_harvester.config import Aria2Config
    from magnet_harvester.services.trackers import TrackerService

log = logging.getLogger(__name__)

_SCHEMA_KEY = "aria2_bindings"
_POLL_PAGE_SIZE = 1000
_POLL_MAX_PAGES = 5
_AUTH_REJECT_CODE = -32001
_DEFAULT_DIR_CACHE_TTL = 60.0
_MISSING_GID_CONCURRENCY = 6


class Aria2RPCError(RuntimeError):
    """服务器明确返回的 JSON-RPC 错误，保留 error code 与 HTTP 状态码以便与网络中断区分。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class Aria2AuthError(RuntimeError):
    """桥接返回 HTTP 401/403 鉴权拒绝（非 JSON-RPC 错误体），请求未执行。"""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class Aria2NotSentError(RuntimeError):
    """连接尚未建立或连接池超时，RPC 请求确定没有发出。"""


def _extract_unique_btih(magnet: str) -> str | None:
    """严格提取磁力中的唯一合法 btih（按 RFC 3986 切分并单次 unquote，不静默截断）。"""
    if not magnet or not magnet.lower().startswith("magnet:?"):
        return None
    query = urlsplit(magnet).query
    hashes: set[str | None] = set()
    for part in query.split("&"):
        if not part:
            continue
        k, sep, v = part.partition("=")
        if not sep:
            continue
        key = (unquote(k) if "%" in k else k).strip().lower()
        if key != "xt":
            continue
        val = (unquote(v) if "%" in v else v).strip()
        if val.lower().startswith("urn:btih:"):
            hashes.add(normalize_infohash(val[9:]))
    if len(hashes) != 1 or None in hashes:
        return None
    h = hashes.pop()
    return h.lower() if h else None


class Aria2BridgeClient:
    submission_timeout = 120.0

    def __init__(
        self,
        config: Aria2Config,
        *,
        db: SQLiteDatabase | None = None,
        trackers: TrackerService | None = None,
    ) -> None:
        self.config = config
        self.trackers = trackers
        self.stats = QBittorrentStats()
        self._client: httpx.AsyncClient | None = None
        self._client_lock = asyncio.Lock()
        self._db: SQLiteDatabase | None = db
        self._owns_db: bool = db is None
        self._submit_lock = asyncio.Lock()
        self._cached_default_dir: tuple[str, float] | None = None

    @property
    def last_error(self) -> str | None:
        return self.stats.last_error

    def _safe_error(self, error: object) -> str:
        message = str(error)
        if self.config.secret:
            message = message.replace(self.config.secret, "[已隐藏]")
        return message[:500]

    def _ensure_db(self) -> SQLiteDatabase:
        if self._db is None:
            self._db = SQLiteDatabase(self.config.state_db_path)
            self._owns_db = True
        return self._db

    async def _ensure_schema(self) -> SQLiteDatabase:
        db = self._ensure_db()
        if not db.is_schema_initialized(_SCHEMA_KEY):
            async with db.write_tx() as conn:
                if not db.is_schema_initialized(_SCHEMA_KEY):
                    await conn.exec_driver_sql(
                        "CREATE TABLE IF NOT EXISTS aria2_bindings ("
                        "endpoint TEXT NOT NULL, hash TEXT NOT NULL, gid TEXT, "
                        "complete INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(endpoint, hash))"
                    )
                    await conn.exec_driver_sql(
                        "CREATE INDEX IF NOT EXISTS idx_aria2_bindings_ep_complete "
                        "ON aria2_bindings(endpoint, complete)"
                    )
                    db.mark_schema_initialized(_SCHEMA_KEY)
        return db

    async def _read_query(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        db = await self._ensure_schema()
        async with db.read_tx() as conn:
            result = await conn.execute(text(sql), params)
            return [tuple(r) for r in result.fetchall()]

    async def _write_query(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        db = await self._ensure_schema()
        async with db.write_tx() as conn:
            result = await conn.execute(text(sql), params)
            if getattr(result, "returns_rows", False) or "RETURNING" in sql.upper():
                return [tuple(r) for r in result.fetchall()]
            return []

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is None:
                self._client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10))
            return self._client

    async def _rpc(self, method: str, params: list | None = None) -> object:
        self.config.validate()
        client = await self._get_http_client()
        request_id = uuid4().hex
        try:
            response = await client.post(
                self.config.rpc_url,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": [f"token:{self.config.secret}", *(params or [])],
                },
            )
            payload: Any = None
            try:
                payload = response.json()
            except ValueError:
                payload = None

            if (
                isinstance(payload, dict)
                and payload.get("jsonrpc") == "2.0"
                and payload.get("id") in (request_id, None)
                and "error" in payload
            ):
                error = payload["error"]
                if isinstance(error, dict):
                    code = error.get("code")
                    message = error.get("message", "RPC 请求失败")
                else:
                    code = None
                    message = error
                raise Aria2RPCError(
                    self._safe_error(message),
                    code=int(code)
                    if isinstance(code, int) and not isinstance(code, bool)
                    else None,
                    http_status=response.status_code,
                )

            if response.status_code in (401, 403):
                raise Aria2AuthError(
                    f"fnOS 桥接鉴权失败（HTTP {response.status_code}）",
                    status_code=response.status_code,
                )

            response.raise_for_status()
            if (
                not isinstance(payload, dict)
                or payload.get("jsonrpc") != "2.0"
                or payload.get("id") != request_id
            ):
                raise ValueError("无效的 JSON-RPC 响应")
            if "result" not in payload:
                raise ValueError("JSON-RPC 响应缺少 result")
            return payload["result"]
        except (httpx.HTTPError, ValueError) as exc:
            error_type = (
                Aria2NotSentError
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                else RuntimeError
            )
            raise error_type(
                f"fnOS 桥接请求失败（{type(exc).__name__}）：{self._safe_error(exc)}"
            ) from None

    @staticmethod
    def _is_pre_submit_auth_rejection(exc: BaseException) -> bool:
        if isinstance(exc, (Aria2NotSentError, Aria2AuthError)):
            return True
        if isinstance(exc, Aria2RPCError):
            if exc.http_status in (401, 403):
                return True
            return exc.code == _AUTH_REJECT_CODE or str(exc) in {"Token 验证失败", "Unauthorized"}
        return False

    async def ping(self) -> bool:
        try:
            version = await self._rpc("aria2.getVersion")
            if not isinstance(version, dict) or "bridged-to-fnos-downloadcenter" not in version.get(
                "enabledFeatures", []
            ):
                raise RuntimeError("目标不是 fnOS 下载中心 Aria2 桥接")
            status = await self._rpc("aria2.getGlobalStat")
            if not isinstance(status, dict) or "numActive" not in status:
                raise RuntimeError("fnOS 下载中心状态响应无效")
        except asyncio.CancelledError:
            self.stats.error("fnOS 下载中心探测超时或已取消")
            raise
        except Exception as exc:
            self.stats.error(self._safe_error(exc))
            return False
        self.stats.error(None)
        return True

    def _normalized_rpc_url(self) -> str:
        """独立校验并归一化 rpc_url（为空返回空串，格式非法抛 ValueError，不依赖 secret/save_path）。"""
        raw = (self.config.rpc_url or "").strip()
        if not raw:
            return ""
        try:
            url = urlsplit(raw)
            port = url.port
            invalid = (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
                or port == 0
                or any(char.isspace() or ord(char) < 32 for char in raw)
            )
        except ValueError:
            invalid = True
        if invalid:
            raise ValueError(
                "RPC 地址必须是有效的 http(s)://主机:端口/jsonrpc，不能包含账号、查询或片段"
            )
        host = url.hostname.lower()
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != {"http": 80, "https": 443}[url.scheme]:
            authority += f":{port}"
        normalized = urlunsplit((url.scheme, authority, url.path.rstrip("/") or "/jsonrpc", "", ""))
        self.config.rpc_url = normalized
        return normalized

    async def purge_terminal_bindings(self, hash_key: str | None = None) -> int:
        """删除 aria2_bindings 中 complete IN (1, 2) 的终态绑定记录；未配置或未建表时返回 0。"""
        if not (self.config.rpc_url or "").strip():
            return 0
        if (
            self._db is None
            and self.config.state_db_path != ":memory:"
            and not Path(self.config.state_db_path).exists()
        ):
            return 0
        db = self._ensure_db()
        if not db.is_schema_initialized(_SCHEMA_KEY):
            async with db.read_tx() as conn:
                exists = (
                    await conn.execute(
                        text(
                            "SELECT 1 FROM sqlite_master "
                            "WHERE type = 'table' AND name = 'aria2_bindings'"
                        )
                    )
                ).fetchone()
            if exists is None:
                return 0
        if hash_key is not None:
            norm = normalize_infohash(hash_key)
            target_hash = norm.lower() if norm else str(hash_key).strip().lower()
            if not target_hash:
                return 0
            async with db.write_tx() as conn:
                res = await conn.execute(
                    text(
                        "DELETE FROM aria2_bindings "
                        "WHERE complete IN (1, 2) AND LOWER(hash) = :h RETURNING hash"
                    ),
                    {"h": target_hash},
                )
                return len(res.fetchall())
        async with db.write_tx() as conn:
            res = await conn.execute(
                text("DELETE FROM aria2_bindings WHERE complete IN (1, 2) RETURNING hash")
            )
            return len(res.fetchall())

    async def _save_dir(self, category: str, save_path: str) -> str:
        base = self.config.save_path
        if not base:
            now = time.monotonic()
            cached = self._cached_default_dir
            if cached is not None and cached[1] > now:
                base = cached[0]
            else:
                options = await self._rpc("aria2.getGlobalOption")
                base = options.get("dir", "") if isinstance(options, dict) else ""
                if base:
                    self._cached_default_dir = (base, now + _DEFAULT_DIR_CACHE_TTL)
        raw_relative = save_path or _safe_fs_segment(category)
        for path in (base, raw_relative):
            if (
                not isinstance(path, str)
                or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or any(part in {".", ".."} for part in path.split("/"))
            ):
                raise ValueError("保存路径不能包含上级目录、反斜线或空字符")
        if not re.match(r"^/vol[1-9]\d*/", base):
            raise ValueError("桥接默认保存目录必须是 NAS 的 /volN/ 路径")
        if raw_relative.startswith("/"):
            if not re.match(r"^/vol[1-9]\d*/", raw_relative):
                raise ValueError("保存目录必须是 NAS 的 /volN/ 路径，不能使用 Docker 内部路径")
            return _resolve_relative_save_path(base, posixpath.normpath(raw_relative))
        if re.match(r"^[A-Za-z]:(?:/|$)", raw_relative):
            raise ValueError("保存目录必须是 NAS 的 /volN/ 路径，不能使用 Windows 盘符路径")
        if save_path:
            segments = [_safe_fs_segment(seg) for seg in raw_relative.split("/") if seg]
            relative = "/".join(segments) if segments else _safe_fs_segment(category)
        else:
            relative = raw_relative
        return _resolve_relative_save_path(base, relative)

    async def _try_backfill_pending_gid(
        self, hash_key: str, *, raise_on_error: bool = False
    ) -> str | None:
        """若桥接任务列表返回匹配 infoHash 的非 removed 任务，安全回填缺失的 gid；查不到绝不自动重发。"""
        try:
            tasks = await self._collect_remote_tasks(needed_gids=None)
        except Exception:
            if raise_on_error:
                raise
            return None
        for gid, task in tasks.items():
            if str(task.get("status") or "").lower() == "removed":
                continue
            info_hash = normalize_infohash(str(task.get("infoHash") or ""))
            if (
                info_hash
                and info_hash.lower() == hash_key
                and re.fullmatch(r"[0-9a-fA-F]{16}", gid)
            ):
                await self._write_query(
                    "UPDATE aria2_bindings SET gid=:gid WHERE endpoint=:ep AND hash=:h AND gid IS NULL",
                    {"gid": gid, "ep": self.config.rpc_url, "h": hash_key},
                )
                return gid
        return None

    async def unlock_pending_binding(self, hash_key: str) -> bool:
        """显式人工确认解锁：先尝试远程回填 GID，确认不在下载器内才删除 gid IS NULL 未决占位行。"""
        normalized = normalize_infohash(hash_key)
        if not normalized:
            return False
        endpoint = self._normalized_rpc_url()
        if not endpoint:
            return False
        norm_lower = normalized.lower()
        async with self._submit_lock:
            rows = await self._read_query(
                "SELECT gid FROM aria2_bindings WHERE endpoint=:ep AND hash=:h",
                {"ep": endpoint, "h": norm_lower},
            )
            if not rows or rows[0][0] is not None:
                return False
            recovered_gid = await self._try_backfill_pending_gid(norm_lower, raise_on_error=True)
            if recovered_gid:
                return False
            matched = await self._write_query(
                "DELETE FROM aria2_bindings WHERE endpoint=:ep AND hash=:h AND gid IS NULL RETURNING hash",
                {"ep": endpoint, "h": norm_lower},
            )
            return bool(matched)

    async def add_magnet(
        self,
        magnet: str,
        category: str,
        save_path: str = "",
        *,
        force_retry: bool = False,
    ) -> bool:
        self.stats.attempted()
        async with self._submit_lock:
            try:
                self.config.validate()
                hash_key = _extract_unique_btih(magnet)
                if not hash_key:
                    raise ValueError("磁力链接格式无效（需要唯一完整 btih）")
                identity = {"ep": self.config.rpc_url, "h": hash_key}
                rows = await self._read_query(
                    "SELECT gid, complete FROM aria2_bindings WHERE endpoint=:ep AND hash=:h",
                    identity,
                )
                if rows:
                    gid, terminal = rows[0]
                    if not gid:
                        recovered_gid = await self._try_backfill_pending_gid(hash_key)
                        if recovered_gid:
                            gid = recovered_gid
                        elif force_retry:
                            await self._write_query(
                                "DELETE FROM aria2_bindings WHERE endpoint=:ep AND hash=:h AND gid IS NULL",
                                identity,
                            )
                            rows = []
                        else:
                            raise RuntimeError(
                                "上次提交结果未知，请先在 NAS 下载中心核对，不能自动重复提交"
                            )
                    if rows:
                        task = {"gid": gid, "status": "removed"}
                        if terminal != 2:
                            try:
                                task = await self._rpc("aria2.tellStatus", [gid])
                            except Aria2RPCError as exc:
                                if str(exc) != f"GID#{gid} is not found":
                                    raise
                        if not isinstance(task, dict) or task.get("gid") != gid:
                            raise RuntimeError("fnOS 返回的任务身份不匹配")
                        if task.get("status") == "error":
                            raise RuntimeError("任务已存在，请在 NAS 下载中心处理错误或恢复任务")
                        if task.get("status") == "removed":
                            await self._write_query(
                                "DELETE FROM aria2_bindings WHERE endpoint=:ep AND hash=:h",
                                identity,
                            )
                            rows = []
                if not rows:
                    directory = await self._save_dir(category, save_path)
                    uri = self.trackers.augment(magnet) if self.trackers else magnet
                    await self._write_query(
                        "INSERT INTO aria2_bindings(endpoint, hash) VALUES (:ep, :h)",
                        identity,
                    )
                    try:
                        gid = await self._rpc("aria2.addUri", [[uri], {"dir": directory}])
                    except BaseException as exc:
                        if self._is_pre_submit_auth_rejection(exc):
                            await self._write_query(
                                "DELETE FROM aria2_bindings WHERE endpoint=:ep AND hash=:h",
                                identity,
                            )
                        raise
                    if not isinstance(gid, str) or not re.fullmatch(r"[0-9a-fA-F]{16}", gid):
                        raise RuntimeError("桥接没有返回有效任务 GID，请在 NAS 下载中心核对")
                    await self._write_query(
                        "UPDATE aria2_bindings SET gid=:gid WHERE endpoint=:ep AND hash=:h",
                        {"gid": gid, **identity},
                    )
                self.stats.succeeded()
                self.stats.error(None)
                return True
            except asyncio.CancelledError:
                self.stats.error("提交被取消，占位记录已保留防重复提交")
                self.stats.failed()
                raise
            except Exception as exc:
                self.stats.error(self._safe_error(exc))
                self.stats.failed()
                return False

    async def _collect_remote_tasks(self, *, needed_gids: set[str] | None) -> dict[str, dict]:
        """有界分页收集桥接任务列表（page_size=1000，上限 5 页），集齐本地活跃 GID 立刻提前终止。"""
        tasks: dict[str, dict] = {}
        active_result = await self._rpc("aria2.tellActive", [])
        if not isinstance(active_result, list):
            raise RuntimeError("fnOS 返回的任务列表无效")
        for task in active_result:
            if not isinstance(task, dict) or not isinstance(task.get("gid"), str):
                raise RuntimeError("fnOS 返回的任务列表含无效任务身份")
            tasks[task["gid"]] = task

        if needed_gids is not None and needed_gids.issubset(tasks.keys()):
            return tasks

        for method in ("aria2.tellWaiting", "aria2.tellStopped"):
            for page in range(_POLL_MAX_PAGES):
                offset = page * _POLL_PAGE_SIZE
                result = await self._rpc(method, [offset, _POLL_PAGE_SIZE])
                if not isinstance(result, list):
                    raise RuntimeError("fnOS 返回的任务列表无效")
                for task in result:
                    if not isinstance(task, dict) or not isinstance(task.get("gid"), str):
                        raise RuntimeError("fnOS 返回的任务列表含无效任务身份")
                    tasks[task["gid"]] = task
                if needed_gids is not None and needed_gids.issubset(tasks.keys()):
                    return tasks
                if len(result) < _POLL_PAGE_SIZE:
                    break
        return tasks

    async def _load_poll_bindings(self, active_hashes: set[str] | None) -> list[tuple]:
        """仅加载未终态（complete=0）及当前仍需对账的活跃 hash 绑定，消除历史全表扫描。"""
        ep = self.config.rpc_url
        if active_hashes is None:
            return await self._read_query(
                "SELECT hash, gid, complete FROM aria2_bindings WHERE endpoint=:ep AND gid IS NOT NULL",
                {"ep": ep},
            )
        rows = await self._read_query(
            "SELECT hash, gid, complete FROM aria2_bindings "
            "WHERE endpoint=:ep AND complete=0 AND gid IS NOT NULL",
            {"ep": ep},
        )
        seen = {r[0] for r in rows}
        normalized_active = {h.strip().lower() for h in active_hashes if h and h.strip()}
        extra = [h for h in normalized_active if h not in seen]
        if extra:
            db = await self._ensure_schema()
            async with db.read_tx() as conn:
                for start in range(0, len(extra), 500):
                    chunk = extra[start : start + 500]
                    params: dict[str, Any] = {"ep": ep}
                    placeholders = []
                    for idx, h in enumerate(chunk):
                        k = f"h_{idx}"
                        params[k] = h
                        placeholders.append(f":{k}")
                    res = await conn.execute(
                        text(
                            "SELECT hash, gid, complete FROM aria2_bindings "
                            f"WHERE endpoint=:ep AND gid IS NOT NULL AND hash IN ({', '.join(placeholders)})"
                        ),
                        params,
                    )
                    rows.extend(tuple(r) for r in res.fetchall())
        return rows

    async def poll_torrent_snapshot_with_removed(
        self, *, active_hashes: set[str] | None = None
    ) -> tuple[dict, set[str]]:
        if not self.config.rpc_url or not self.config.secret:
            return {}, set()
        self.config.validate()
        rows = await self._load_poll_bindings(active_hashes)
        snapshot: dict = {}
        removed: set[str] = set()
        newly_removed: list[tuple[str, str]] = []
        newly_completed: list[tuple[str, str]] = []
        tasks: dict[str, dict] = {}

        needed_gids = {gid for _, gid, terminal in rows if terminal == 0}
        if needed_gids:
            tasks = await self._collect_remote_tasks(needed_gids=needed_gids)

        # 缺失的 GID 并发补查 tellStatus（有界并发），避免批量删除时串行 N+1 RPC 拖慢同步。
        missing_gids = [gid for _, gid, terminal in rows if terminal == 0 and gid not in tasks]
        missing_results: dict[str, dict | Exception] = {}
        if missing_gids:
            sem = asyncio.Semaphore(_MISSING_GID_CONCURRENCY)

            async def _fetch_one(gid: str) -> None:
                async with sem:
                    try:
                        missing_results[gid] = await self._rpc("aria2.tellStatus", [gid])  # type: ignore[assignment]
                    except Exception as exc:
                        missing_results[gid] = exc

            await asyncio.gather(*(_fetch_one(g) for g in dict.fromkeys(missing_gids)))

        statuses = {
            "active": TaskStatus.downloading,
            "waiting": TaskStatus.queued,
            "paused": TaskStatus.paused,
            "complete": TaskStatus.success,
            "error": TaskStatus.error,
        }
        for hash_key, gid, terminal in rows:
            if terminal == 2:
                removed.add(hash_key)
                continue
            if terminal == 1:
                task: Any = {"gid": gid, "status": "complete"}
            elif gid in tasks:
                task = tasks[gid]
            else:
                res = missing_results.get(gid)
                if isinstance(res, Aria2RPCError) and str(res) == f"GID#{gid} is not found":
                    removed.add(hash_key)
                    newly_removed.append((hash_key, gid))
                    continue
                if isinstance(res, Exception):
                    raise res
                task = res

            if not isinstance(task, dict) or task.get("gid") != gid:
                raise RuntimeError("fnOS 返回的任务身份不匹配")
            state = task.get("status")
            if state == "removed":
                removed.add(hash_key)
                if terminal != 2:
                    newly_removed.append((hash_key, gid))
                continue
            if state not in statuses:
                raise RuntimeError("fnOS 返回未知任务状态")
            try:
                total = max(0, int(task.get("totalLength") or 0))
                done = max(0, int(task.get("completedLength") or 0))
            except (TypeError, ValueError):
                log.warning("aria2 任务字节字段格式异常 gid=%s，进度按 0 处理", gid)
                total = 0
                done = 0
            progress = 100 if state == "complete" else min(100, done / total * 100) if total else 0
            snapshot[hash_key] = {
                "download_state": {
                    "status": statuses[state],
                    "progress": round(progress, 1),
                    "torrent_state": f"aria2:{state}",
                    "error_msg": self._safe_error(task.get("errorMessage") or "下载任务出错")
                    if state == "error"
                    else None,
                }
            }
            if state == "complete" and terminal != 1:
                newly_completed.append((hash_key, gid))

        if newly_removed or newly_completed:
            db = await self._ensure_schema()
            async with db.write_tx() as conn:
                for hash_key, gid in newly_removed:
                    res = await conn.execute(
                        text(
                            "UPDATE aria2_bindings SET complete=2 "
                            "WHERE endpoint=:ep AND hash=:h AND gid=:gid RETURNING hash"
                        ),
                        {"ep": self.config.rpc_url, "h": hash_key, "gid": gid},
                    )
                    if not res.fetchall():
                        removed.discard(hash_key)
                for hash_key, gid in newly_completed:
                    res = await conn.execute(
                        text(
                            "UPDATE aria2_bindings SET complete=1 "
                            "WHERE endpoint=:ep AND hash=:h AND gid=:gid RETURNING hash"
                        ),
                        {"ep": self.config.rpc_url, "h": hash_key, "gid": gid},
                    )
                    if not res.fetchall():
                        snapshot.pop(hash_key, None)

        if removed:
            still_removed: set[str] = set()
            removed_list = list(removed)
            db = await self._ensure_schema()
            async with db.read_tx() as conn:
                for start in range(0, len(removed_list), 500):
                    chunk = removed_list[start : start + 500]
                    params: dict[str, Any] = {"ep": self.config.rpc_url}
                    placeholders = []
                    for idx, h in enumerate(chunk):
                        k = f"rh_{idx}"
                        params[k] = h
                        placeholders.append(f":{k}")
                    res = await conn.execute(
                        text(
                            "SELECT hash FROM aria2_bindings "
                            f"WHERE endpoint=:ep AND complete=2 AND hash IN ({', '.join(placeholders)})"
                        ),
                        params,
                    )
                    still_removed.update(str(r[0]) for r in res.fetchall())
            removed &= still_removed
        return snapshot, removed

    def get_stats(self) -> dict:
        return self.stats.as_dict()

    def is_healthy(self) -> bool:
        return self.stats.consecutive_failures < 3

    async def close(self) -> None:
        self._cached_default_dir = None
        try:
            await asyncio.wait_for(self._submit_lock.acquire(), timeout=10.0)
            self._submit_lock.release()
        except (asyncio.TimeoutError, Exception):
            log.warning("等待旧 aria2 客户端在途提交排空超时，继续清理")

        async with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            await client.aclose()

        if self._owns_db and self._db is not None:
            db = self._db
            self._db = None
            await db.dispose()
