"""采集任务与上报事件的原生异步持久化（共享 SQLiteDatabase 引擎）。

两张表，和资源库共用一个 SQLite 文件（``STORE_DB_PATH``）：
- ``ingest_events``：Mac 上报事件的幂等表（``ON CONFLICT(event_id) DO NOTHING``），带 ``created_at DESC`` 索引。
- ``crawl_jobs``：一个网址 = 一个任务。任务状态落盘，重启续跑不丢活。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, List, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import text

from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.utils.timeutil import iso_utc, utc_now

log = logging.getLogger(__name__)

_SCHEMA_KEY = "crawl_jobs"
_CANONICAL_HASH_RE = re.compile(r"^[0-9A-F]{40}$")


def _canonical_url(url: str) -> str:
    """任务去重用的网址键：小写 scheme/host、去默认端口与 fragment、路径去尾部斜杠。"""
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return raw
    if not parts.scheme or not host:
        return raw
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}.get(parts.scheme.lower()):
        netloc = f"{netloc}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, parts.query, ""))


class JobStatus:
    """抓取任务状态。"""

    queued = "queued"
    running = "running"
    done = "done"
    error = "error"

    ACTIVE = (queued, running)


REASON_LABELS = {
    "no_magnet": "页面里没有磁力",
    "blocked": "被站点挡住",
    "timeout": "抓取超时",
    "http_error": "页面请求失败",
    "parse_error": "页面解析失败",
    "unsafe_url": "网址不安全",
    "browser_unavailable": "浏览器不可用",
    "crawl_error": "抓取出错",
}


def reason_label(reason: str | None, message: str = "") -> str:
    """把原因代码翻成人话；已经是人话（原始消息）就原样返回。"""
    text_val = (reason or "").strip()
    if not text_val:
        return (message or "").strip()
    return REASON_LABELS.get(text_val) or text_val


@dataclass
class CrawlJob:
    """一次「网址 → 磁力」抓取任务。"""

    job_id: str
    url: str
    batch_id: str = ""
    depth: int = 1
    status: str = JobStatus.queued
    source: str = "mac"
    reason: str = ""
    message: str = ""
    found: int = 0
    added: int = 0
    duplicates: int = 0
    pages: int = 0
    browser_used: bool = False
    first_item_ms: Optional[int] = None
    elapsed_ms: Optional[int] = None
    errors: List[dict] = field(default_factory=list)
    attempts: int = 0
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    updated_at: str = ""
    submitted_hashes: List[str] = field(default_factory=list)
    submission_unknown: bool = True

    @property
    def submitted(self) -> int:
        return len(set(self.submitted_hashes))

    @property
    def submission_summary(self) -> str:
        out = f"{self.summary}；已确认提交下载 {self.submitted} 条"
        if self.submission_unknown:
            out += "（历史或中断记录不完整，其余提交结果未知）"
        if self.errors and self.status == JobStatus.done:
            out += f"；有 {len(self.errors)} 条抓取错误，结果可能不完整"
        return out

    @property
    def reason_label(self) -> str:
        if not self.reason:
            return ""
        message = self.errors[-1]["msg"] if self.errors else ""
        return reason_label(self.reason, message)

    @property
    def summary(self) -> str:
        if self.status == JobStatus.done:
            if self.added:
                out = f"从 1 个网址收到 {self.added} 条"
                if self.duplicates:
                    out += f"（{self.duplicates} 条库里已有）"
                return out
            if self.found:
                return f"从 1 个网址找到 {self.found} 条，全部已在库里"
            label = self.reason_label
            return "没有找到磁力" + (f"：{label}" if label else "")
        if self.status == JobStatus.error:
            label = self.reason_label
            return "抓取失败" + (f"：{label}" if label else "")
        if self.status == JobStatus.running:
            return f"正在找磁力…已收到 {self.added} 条"
        return "等待抓取"

    def as_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "batch_id": self.batch_id,
            "url": self.url,
            "depth": self.depth,
            "status": self.status,
            "source": self.source,
            "reason": self.reason,
            "reason_label": self.reason_label,
            "message": self.message,
            "found": self.found,
            "added": self.added,
            "submitted": self.submitted,
            "submission_unknown": self.submission_unknown,
            "submission_summary": self.submission_summary,
            "duplicates": self.duplicates,
            "pages": self.pages,
            "browser_used": self.browser_used,
            "first_item_ms": self.first_item_ms,
            "elapsed_ms": self.elapsed_ms,
            "errors": list(self.errors),
            "attempts": self.attempts,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
            "summary": self.summary,
        }


@dataclass
class IngestRecord:
    """一条上报事件的处理结果（幂等键 event_id）。"""

    event_id: str
    kind: str
    value_hash: str
    status: str
    item_id: str = ""
    job_id: str = ""
    reason: str = ""
    created_at: str = ""

    def as_response(self) -> dict:
        return {
            "ok": self.status != "rejected",
            "status": self.status,
            "item_id": self.item_id or None,
            "job_id": self.job_id or None,
            "reason": self.reason or "",
            "event_id": self.event_id,
        }


def _now() -> str:
    return iso_utc(utc_now())


_JOB_COLUMNS = (
    "job_id",
    "batch_id",
    "url",
    "depth",
    "status",
    "source",
    "reason",
    "message",
    "found",
    "added",
    "duplicates",
    "pages",
    "browser_used",
    "first_item_ms",
    "elapsed_ms",
    "errors",
    "attempts",
    "created_at",
    "started_at",
    "finished_at",
    "updated_at",
    "submitted_hashes",
    "submission_unknown",
)

_INSERT_JOB_SQL = text(
    f"INSERT OR REPLACE INTO crawl_jobs ({', '.join(_JOB_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in _JOB_COLUMNS)})"
)

_CREATE_JOBS_SQL = """
CREATE TABLE IF NOT EXISTS crawl_jobs (
    job_id TEXT PRIMARY KEY,
    batch_id TEXT DEFAULT '',
    url TEXT NOT NULL,
    depth INTEGER DEFAULT 1,
    status TEXT NOT NULL,
    source TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    message TEXT DEFAULT '',
    found INTEGER DEFAULT 0,
    added INTEGER DEFAULT 0,
    duplicates INTEGER DEFAULT 0,
    pages INTEGER DEFAULT 0,
    browser_used INTEGER DEFAULT 0,
    first_item_ms INTEGER,
    elapsed_ms INTEGER,
    errors TEXT DEFAULT '[]',
    attempts INTEGER DEFAULT 0,
    created_at TEXT,
    started_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT '',
    updated_at TEXT,
    submitted_hashes TEXT DEFAULT '[]',
    submission_unknown INTEGER DEFAULT 1
)
"""

_CREATE_EVENTS_SQL = """
CREATE TABLE IF NOT EXISTS ingest_events (
    event_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    value_hash TEXT DEFAULT '',
    status TEXT NOT NULL,
    item_id TEXT DEFAULT '',
    job_id TEXT DEFAULT '',
    reason TEXT DEFAULT '',
    created_at TEXT
)
"""


class JobStore:
    """crawl_jobs + ingest_events 的原生异步持久化适配器（共享 SQLiteDatabase）。"""

    MAX_EVENTS = 5000
    MAX_JOBS = 500
    QUEUED_RETENTION_DAYS = 7
    _PRUNE_EVERY = 200

    def __init__(
        self,
        db_path: str | Path = "data/magnet_items.db",
        *,
        db: SQLiteDatabase | None = None,
    ):
        self._db_path = Path(db_path) if db is None else Path(db.db_path)
        self._db = db if db is not None else SQLiteDatabase(db_path)
        self._owns_db = db is None
        self._writes_since_prune = 0

    @property
    def db(self) -> SQLiteDatabase:
        return self._db

    async def close(self) -> None:
        if self._owns_db:
            await self._db.dispose()

    async def ensure_schema(self) -> None:
        if self._db.is_schema_initialized(_SCHEMA_KEY):
            return
        async with self._db.write_tx() as conn:
            if self._db.is_schema_initialized(_SCHEMA_KEY):
                return
            await conn.exec_driver_sql(_CREATE_JOBS_SQL)
            await conn.exec_driver_sql(_CREATE_EVENTS_SQL)
            rows = (await conn.exec_driver_sql("PRAGMA table_info(crawl_jobs)")).fetchall()
            columns = {row[1] for row in rows}
            if "submitted_hashes" not in columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE crawl_jobs ADD COLUMN submitted_hashes TEXT DEFAULT '[]'"
                )
            if "submission_unknown" not in columns:
                await conn.exec_driver_sql(
                    "ALTER TABLE crawl_jobs ADD COLUMN submission_unknown INTEGER DEFAULT 1"
                )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_crawl_jobs_created ON crawl_jobs(created_at DESC)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_crawl_jobs_status ON crawl_jobs(status)"
            )
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS idx_ingest_events_created "
                "ON ingest_events(created_at DESC)"
            )
            self._db.mark_schema_initialized(_SCHEMA_KEY)

    def _bump_prune_counter(self) -> bool:
        self._writes_since_prune += 1
        if self._writes_since_prune >= self._PRUNE_EVERY:
            self._writes_since_prune = 0
            return True
        return False

    async def create(self, job: CrawlJob) -> CrawlJob:
        await self.ensure_schema()
        now = _now()
        job.created_at = job.created_at or now
        job.updated_at = job.updated_at or job.created_at
        should_prune = self._bump_prune_counter()
        async with self._db.write_tx() as conn:
            await conn.execute(_INSERT_JOB_SQL, self._row_from_job(job))
        if should_prune:
            await self.prune()
        return job

    async def get(self, job_id: str) -> Optional[CrawlJob]:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT * FROM crawl_jobs WHERE job_id = :job_id"),
                        {"job_id": job_id},
                    )
                )
                .mappings()
                .fetchone()
            )
        return self._job_from_row(row)

    async def update(self, job_id: str, **fields) -> Optional[CrawlJob]:
        await self.ensure_schema()
        if not fields:
            return await self.get(job_id)
        unknown = [k for k in fields if k not in _JOB_COLUMNS]
        if unknown:
            raise ValueError(f"未知的任务字段: {unknown}")
        params = dict(self._coerce_fields(fields))
        params["job_id"] = job_id
        params["updated_at"] = _now()
        assignments = ", ".join(f"{name} = :{name}" for name in params if name != "job_id")
        async with self._db.write_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            f"UPDATE crawl_jobs SET {assignments} WHERE job_id = :job_id RETURNING *"
                        ),
                        params,
                    )
                )
                .mappings()
                .fetchone()
            )
        return self._job_from_row(row)

    async def update_if_not_active(self, job_id: str, **fields) -> Optional[CrawlJob]:
        """单 SQL 原子条件更新：仅当任务不在活跃态（queued / running）时更新，防并发重试竞态。"""
        await self.ensure_schema()
        if not fields:
            return None
        unknown = [k for k in fields if k not in _JOB_COLUMNS]
        if unknown:
            raise ValueError(f"未知的任务字段: {unknown}")
        params = dict(self._coerce_fields(fields))
        params["job_id"] = job_id
        params["updated_at"] = _now()
        params["active_0"] = JobStatus.queued
        params["active_1"] = JobStatus.running
        assignments = ", ".join(
            f"{name} = :{name}" for name in params if name not in {"job_id", "active_0", "active_1"}
        )
        async with self._db.write_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            f"UPDATE crawl_jobs SET {assignments} "
                            "WHERE job_id = :job_id AND status NOT IN (:active_0, :active_1) "
                            "RETURNING *"
                        ),
                        params,
                    )
                )
                .mappings()
                .fetchone()
            )
        return self._job_from_row(row)

    async def list(self, limit: int = 20, status: Optional[str] = None) -> List[CrawlJob]:
        await self.ensure_schema()
        limit = max(0, min(int(limit), 200))
        if limit == 0:
            return []
        sql = "SELECT * FROM crawl_jobs"
        params: dict[str, Any] = {"limit": limit}
        if status:
            sql += " WHERE status = :status"
            params["status"] = status
        sql += " ORDER BY created_at DESC LIMIT :limit"
        async with self._db.read_tx() as conn:
            rows = (await conn.execute(text(sql), params)).mappings().fetchall()
        return [job for row in rows if (job := self._job_from_row(row)) is not None]

    async def find_active_by_url(
        self, url: str, *, source: Optional[str] = None
    ) -> Optional[CrawlJob]:
        await self.ensure_schema()
        target = _canonical_url(url)
        async with self._db.read_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM crawl_jobs "
                            "WHERE status IN (:s0, :s1) ORDER BY created_at DESC"
                        ),
                        {"s0": JobStatus.queued, "s1": JobStatus.running},
                    )
                )
                .mappings()
                .fetchall()
            )
        for row in rows:
            job = self._job_from_row(row)
            if (
                job is not None
                and (source is None or job.source == source)
                and _canonical_url(job.url) == target
            ):
                return job
        return None

    async def claim_resumable(self, max_attempts: int = 2) -> List[str]:
        await self.ensure_schema()
        resumed: List[str] = []
        now = _now()
        async with self._db.write_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT * FROM crawl_jobs "
                            "WHERE status IN (:s0, :s1) ORDER BY created_at ASC"
                        ),
                        {"s0": JobStatus.queued, "s1": JobStatus.running},
                    )
                )
                .mappings()
                .fetchall()
            )
            for row in rows:
                job = self._job_from_row(row)
                if job is None:
                    continue
                if job.status == JobStatus.queued:
                    if job.attempts >= max_attempts:
                        await conn.execute(
                            text(
                                "UPDATE crawl_jobs SET submission_unknown=1, status=:st, "
                                "reason=:reason, message=:msg, finished_at=:now, updated_at=:now "
                                "WHERE job_id=:job_id"
                            ),
                            {
                                "st": JobStatus.error,
                                "reason": "服务重启多次仍未完成，已停止自动重试",
                                "msg": "需要手动重试",
                                "now": now,
                                "job_id": job.job_id,
                            },
                        )
                        continue
                    await conn.execute(
                        text(
                            "UPDATE crawl_jobs SET message=:msg, updated_at=:now "
                            "WHERE job_id=:job_id"
                        ),
                        {"msg": "服务重启后继续", "now": now, "job_id": job.job_id},
                    )
                    resumed.append(job.job_id)
                    continue
                if job.attempts >= max_attempts:
                    await conn.execute(
                        text(
                            "UPDATE crawl_jobs SET submission_unknown=1, status=:st, "
                            "reason=:reason, message=:msg, finished_at=:now, updated_at=:now "
                            "WHERE job_id=:job_id"
                        ),
                        {
                            "st": JobStatus.error,
                            "reason": "服务重启多次仍未完成，已停止自动重试",
                            "msg": "需要手动重试",
                            "now": now,
                            "job_id": job.job_id,
                        },
                    )
                    continue
                await conn.execute(
                    text(
                        "UPDATE crawl_jobs SET submission_unknown=1, status=:st, "
                        "attempts=attempts+1, message=:msg, updated_at=:now WHERE job_id=:job_id"
                    ),
                    {
                        "st": JobStatus.queued,
                        "msg": "服务重启后继续",
                        "now": now,
                        "job_id": job.job_id,
                    },
                )
                resumed.append(job.job_id)
        return resumed

    async def counts(self) -> dict:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            rows = (
                await conn.execute(text("SELECT status, COUNT(*) FROM crawl_jobs GROUP BY status"))
            ).fetchall()
        by_status = {row[0]: int(row[1]) for row in rows}
        return {
            "total": sum(by_status.values()),
            "queued": by_status.get(JobStatus.queued, 0),
            "running": by_status.get(JobStatus.running, 0),
            "done": by_status.get(JobStatus.done, 0),
            "error": by_status.get(JobStatus.error, 0),
        }

    async def status_snapshot(
        self, *, job_limit: int = 20, event_limit: int = 8
    ) -> tuple[dict, List[CrawlJob], List[IngestRecord], Optional[str]]:
        """单只读事务一次性读取状态面板所需全部 Job/Event 快照。"""
        await self.ensure_schema()
        j_lim = max(0, min(int(job_limit), 200))
        e_lim = max(0, min(int(event_limit), 100))
        async with self._db.read_tx() as conn:
            cnt_rows = (
                await conn.execute(text("SELECT status, COUNT(*) FROM crawl_jobs GROUP BY status"))
            ).fetchall()
            job_rows = (
                (
                    await conn.execute(
                        text("SELECT * FROM crawl_jobs ORDER BY created_at DESC LIMIT :limit"),
                        {"limit": j_lim},
                    )
                )
                .mappings()
                .fetchall()
                if j_lim > 0
                else []
            )
            ev_rows = (
                (
                    await conn.execute(
                        text("SELECT * FROM ingest_events ORDER BY created_at DESC LIMIT :limit"),
                        {"limit": e_lim},
                    )
                )
                .mappings()
                .fetchall()
                if e_lim > 0
                else []
            )
        by_status = {row[0]: int(row[1]) for row in cnt_rows}
        counts = {
            "total": sum(by_status.values()),
            "queued": by_status.get(JobStatus.queued, 0),
            "running": by_status.get(JobStatus.running, 0),
            "done": by_status.get(JobStatus.done, 0),
            "error": by_status.get(JobStatus.error, 0),
        }
        jobs = [j for r in job_rows if (j := self._job_from_row(r)) is not None]
        events = [e for r in ev_rows if (e := self._record_from_row(r)) is not None]
        last_at = events[0].created_at if events else None
        return counts, jobs, events, last_at

    async def get_event(self, event_id: str) -> Optional[IngestRecord]:
        await self.ensure_schema()
        if not event_id:
            return None
        async with self._db.read_tx() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT * FROM ingest_events WHERE event_id = :event_id"),
                        {"event_id": event_id},
                    )
                )
                .mappings()
                .fetchone()
            )
        return self._record_from_row(row)

    async def record_event(
        self,
        *,
        event_id: str,
        kind: str,
        value_hash: str,
        status: str,
        item_id: str = "",
        job_id: str = "",
        reason: str = "",
    ) -> IngestRecord:
        await self.ensure_schema()
        record = IngestRecord(
            event_id=event_id,
            kind=kind,
            value_hash=value_hash,
            status=status,
            item_id=item_id,
            job_id=job_id,
            reason=reason,
            created_at=_now(),
        )
        async with self._db.write_tx() as conn:
            result = await conn.execute(
                text(
                    "INSERT INTO ingest_events "
                    "(event_id, kind, value_hash, status, item_id, job_id, reason, created_at) "
                    "VALUES (:event_id, :kind, :value_hash, :status, :item_id, :job_id, :reason, :created_at) "
                    "ON CONFLICT(event_id) DO NOTHING"
                ),
                {
                    "event_id": record.event_id,
                    "kind": record.kind,
                    "value_hash": record.value_hash,
                    "status": record.status,
                    "item_id": record.item_id,
                    "job_id": record.job_id,
                    "reason": record.reason,
                    "created_at": record.created_at,
                },
            )
            if (result.rowcount or 0) == 0:
                existing = (
                    (
                        await conn.execute(
                            text("SELECT * FROM ingest_events WHERE event_id = :event_id"),
                            {"event_id": event_id},
                        )
                    )
                    .mappings()
                    .fetchone()
                )
                if existing is not None:
                    return self._record_from_row(existing) or record
            if self._bump_prune_counter():
                await self._prune_in_tx(conn)
        return record

    async def prune(self) -> None:
        await self.ensure_schema()
        async with self._db.write_tx() as conn:
            await self._prune_in_tx(conn)

    async def _prune_in_tx(self, conn: Any) -> None:
        try:
            await conn.execute(
                text(
                    "DELETE FROM ingest_events WHERE event_id NOT IN "
                    "(SELECT event_id FROM ingest_events ORDER BY created_at DESC LIMIT :max_events)"
                ),
                {"max_events": self.MAX_EVENTS},
            )
            await conn.execute(
                text(
                    "DELETE FROM crawl_jobs WHERE status NOT IN (:s0, :s1) AND job_id NOT IN "
                    "(SELECT job_id FROM crawl_jobs ORDER BY created_at DESC LIMIT :max_jobs)"
                ),
                {"s0": JobStatus.queued, "s1": JobStatus.running, "max_jobs": self.MAX_JOBS},
            )
            cutoff = iso_utc(utc_now() - timedelta(days=self.QUEUED_RETENTION_DAYS))
            await conn.execute(
                text(
                    "DELETE FROM crawl_jobs WHERE status = :st "
                    "AND COALESCE(NULLIF(updated_at, ''), created_at) < :cutoff"
                ),
                {"st": JobStatus.queued, "cutoff": cutoff},
            )
        except Exception:
            log.warning("清理历史事件/任务失败", exc_info=True)

    async def last_event_at(self) -> Optional[str]:
        await self.ensure_schema()
        async with self._db.read_tx() as conn:
            val = (await conn.execute(text("SELECT MAX(created_at) FROM ingest_events"))).scalar()
        return str(val) if val else None

    async def recent_events(self, limit: int = 10) -> List[IngestRecord]:
        await self.ensure_schema()
        limit = max(0, min(int(limit), 100))
        if limit == 0:
            return []
        async with self._db.read_tx() as conn:
            rows = (
                (
                    await conn.execute(
                        text("SELECT * FROM ingest_events ORDER BY created_at DESC LIMIT :limit"),
                        {"limit": limit},
                    )
                )
                .mappings()
                .fetchall()
            )
        return [rec for row in rows if (rec := self._record_from_row(row)) is not None]

    # ── 行 ↔ 对象 ─────────────────────────

    @staticmethod
    def _record_from_row(row: Mapping[str, Any] | None) -> Optional[IngestRecord]:
        if row is None:
            return None
        return IngestRecord(
            event_id=row["event_id"],
            kind=row["kind"],
            value_hash=row["value_hash"],
            status=row["status"],
            item_id=row["item_id"],
            job_id=row["job_id"],
            reason=row["reason"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _coerce_fields(fields: dict) -> dict:
        coerced = dict(fields)
        if "errors" in coerced:
            coerced["errors"] = json.dumps(coerced["errors"], ensure_ascii=False)
        if "browser_used" in coerced:
            coerced["browser_used"] = 1 if coerced["browser_used"] else 0
        if "submitted_hashes" in coerced:
            coerced["submitted_hashes"] = json.dumps(coerced["submitted_hashes"])
        if "submission_unknown" in coerced:
            coerced["submission_unknown"] = int(coerced["submission_unknown"])
        return coerced

    @classmethod
    def _row_from_job(cls, job: CrawlJob) -> dict:
        return {
            "job_id": job.job_id,
            "batch_id": job.batch_id,
            "url": job.url,
            "depth": job.depth,
            "status": job.status,
            "source": job.source,
            "reason": job.reason,
            "message": job.message,
            "found": job.found,
            "added": job.added,
            "duplicates": job.duplicates,
            "pages": job.pages,
            "browser_used": 1 if job.browser_used else 0,
            "first_item_ms": job.first_item_ms,
            "elapsed_ms": job.elapsed_ms,
            "errors": json.dumps(job.errors, ensure_ascii=False),
            "attempts": job.attempts,
            "created_at": job.created_at,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "updated_at": job.updated_at,
            "submitted_hashes": json.dumps(job.submitted_hashes),
            "submission_unknown": int(job.submission_unknown),
        }

    @classmethod
    def _job_from_row(cls, row: Mapping[str, Any] | None) -> Optional[CrawlJob]:
        if row is None:
            return None
        try:
            errors = json.loads(row["errors"] or "[]")
        except (TypeError, ValueError):
            errors = []
        submission_unknown = row["submission_unknown"] != 0
        try:
            hashes = json.loads(row["submitted_hashes"])
            if not isinstance(hashes, list) or any(
                not isinstance(v, str) or not _CANONICAL_HASH_RE.match(v) for v in hashes
            ):
                raise ValueError("无效的提交回执")
        except (TypeError, ValueError):
            hashes = []
            submission_unknown = True
        return CrawlJob(
            submitted_hashes=list(dict.fromkeys(hashes)),
            submission_unknown=submission_unknown,
            job_id=row["job_id"],
            url=row["url"],
            batch_id=row["batch_id"] or "",
            depth=row["depth"] or 1,
            status=row["status"],
            source=row["source"] or "",
            reason=row["reason"] or "",
            message=row["message"] or "",
            found=row["found"] or 0,
            added=row["added"] or 0,
            duplicates=row["duplicates"] or 0,
            pages=row["pages"] or 0,
            browser_used=bool(row["browser_used"]),
            first_item_ms=row["first_item_ms"],
            elapsed_ms=row["elapsed_ms"],
            errors=errors if isinstance(errors, list) else [],
            attempts=row["attempts"] or 0,
            created_at=row["created_at"] or "",
            started_at=row["started_at"] or "",
            finished_at=row["finished_at"] or "",
            updated_at=row["updated_at"] or "",
        )

    async def dispose(self) -> None:
        await self.close()
