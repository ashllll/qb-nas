"""采集任务与上报事件的持久化。

两张表，和资源库共用一个 SQLite 文件（``STORE_DB_PATH``）：

- ``ingest_events``：Mac 上报事件的幂等表。同一 ``event_id`` 重发只处理一次，
  并原样返回第一次的结果（accepted/duplicate/rejected）。
- ``crawl_jobs``：一个网址 = 一个任务。任务状态落盘，服务重启后未完成的任务
  会被重新排上（见 ``JobStore.claim_resumable``），所以「没干完的活能接着做」。

时间戳一律 UTC ISO-8601（带 ``+00:00``），见 ``utils.timeutil``；字典序即时间序。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Optional
from urllib.parse import urlsplit, urlunsplit

from magnet_harvester.utils.infohash import normalize_infohash
from magnet_harvester.utils.timeutil import iso_utc, utc_now

log = logging.getLogger(__name__)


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
    # 与台里 工具/投递.py 的判定一致：任务结束只有 done / error 两种
    error = "error"

    ACTIVE = (queued, running)


# 失败原因代码 → 给用户看的中文。代码本身留在 reason 里给机器判读，UI 只显示这句话。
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
    text = (reason or "").strip()
    if not text:
        return (message or "").strip()
    label = REASON_LABELS.get(text)
    if label:
        return label
    return text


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
    # 历史任务没有回执；中断可能发生在下载成功与回执落盘之间。
    submission_unknown: bool = True

    @property
    def submitted(self) -> int:
        """曾观察到已提交状态的唯一条目数，不代表本次新增或文件下载完成。"""
        return len(set(self.submitted_hashes))

    @property
    def submission_summary(self) -> str:
        text = f"{self.summary}；已确认提交下载 {self.submitted} 条"
        if self.submission_unknown:
            text += "（历史或中断记录不完整，其余提交结果未知）"
        if self.errors and self.status == JobStatus.done:
            text += f"；有 {len(self.errors)} 条抓取错误，结果可能不完整"
        return text

    @property
    def reason_label(self) -> str:
        """任务没有 reason（成功）时为空；有 reason 才翻译，避免成功任务挂着失败文案。"""
        if not self.reason:
            return ""
        message = self.errors[-1]["msg"] if self.errors else ""
        return reason_label(self.reason, message)

    @property
    def summary(self) -> str:
        """给用户看的一句话：「从 1 个网址收到 8 条」。"""
        if self.status == JobStatus.done:
            if self.added:
                text = f"从 1 个网址收到 {self.added} 条"
                if self.duplicates:
                    text += f"（{self.duplicates} 条库里已有）"
                return text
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
        data = {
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
        }
        data["summary"] = self.summary
        return data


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


class JobStore:
    """crawl_jobs + ingest_events 的 SQLite 适配器（线程安全，短连接）。"""

    # 同步 SQLite 会阻塞调用线程；async 调用方走下面的 AsyncJobStore 丢到线程池。
    blocks_event_loop = True

    # 常驻服务会一直往里写：留存上限够回溯，又不让库无限长。
    MAX_EVENTS = 5000
    MAX_JOBS = 500
    # 排队超过这么多天还没跑的，按死任务清掉（否则豁免清理会变成无限增长）。
    QUEUED_RETENTION_DAYS = 7
    _PRUNE_EVERY = 200

    def __init__(self, db_path: str | Path = "data/magnet_items.db"):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._writes_since_prune = 0
        self._init_db()

    # ── 连接 ──────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), isolation_level="DEFERRED")
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        return closing(conn)

    def _init_db(self) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                """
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
                    updated_at TEXT
                )
                """
            )
            db.execute(
                """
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
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(crawl_jobs)")}
            if "submitted_hashes" not in columns:
                db.execute("ALTER TABLE crawl_jobs ADD COLUMN submitted_hashes TEXT DEFAULT '[]'")
            if "submission_unknown" not in columns:
                db.execute("ALTER TABLE crawl_jobs ADD COLUMN submission_unknown INTEGER DEFAULT 1")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_crawl_jobs_created ON crawl_jobs(created_at DESC)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_crawl_jobs_status ON crawl_jobs(status)")
            db.commit()

    # ── crawl_jobs ────────────────────────

    def create(self, job: CrawlJob) -> CrawlJob:
        now = _now()
        job.created_at = job.created_at or now
        job.updated_at = now
        with self._lock, self._connect() as db:
            db.execute(
                f"INSERT OR REPLACE INTO crawl_jobs ({', '.join(_JOB_COLUMNS)}) "
                f"VALUES ({', '.join(':' + c for c in _JOB_COLUMNS)})",
                self._row_from_job(job),
            )
            db.commit()
        # 页面直接建的任务不会经过 record_event，清理只能靠这里触发，否则表只增不减。
        self._maybe_prune()
        return job

    def get(self, job_id: str) -> Optional[CrawlJob]:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT * FROM crawl_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job_from_row(row)

    def update(self, job_id: str, **fields) -> Optional[CrawlJob]:
        if not fields:
            return self.get(job_id)
        unknown = [k for k in fields if k not in _JOB_COLUMNS]
        if unknown:
            raise ValueError(f"未知的任务字段: {unknown}")
        params = dict(self._coerce_fields(fields))
        params["job_id"] = job_id
        params["updated_at"] = _now()
        assignments = ", ".join(f"{name} = :{name}" for name in params if name != "job_id")
        # 同一条连接里写完顺手读回：再调 get() 会多开一次连接，任务越密代价越明显。
        with self._lock, self._connect() as db:
            db.execute(f"UPDATE crawl_jobs SET {assignments} WHERE job_id = :job_id", params)
            db.commit()
            row = db.execute("SELECT * FROM crawl_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._job_from_row(row)

    def list(self, limit: int = 20, status: Optional[str] = None) -> List[CrawlJob]:
        limit = max(0, min(int(limit), 200))
        if limit == 0:
            return []
        sql = "SELECT * FROM crawl_jobs"
        params: list = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [job for row in rows if (job := self._job_from_row(row)) is not None]

    def find_active_by_url(self, url: str, *, source: Optional[str] = None) -> Optional[CrawlJob]:
        """复用同网址（可指定来源）的排队/进行中任务，避免重复抓取。

        比较归一化后的网址：/a 与 /a/、大小写主机名、默认端口都算同一个。
        """
        target = _canonical_url(url)
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT * FROM crawl_jobs WHERE status IN (?, ?) ORDER BY created_at DESC",
                JobStatus.ACTIVE,
            ).fetchall()
        for row in rows:
            job = self._job_from_row(row)
            if (
                job is not None
                and (source is None or job.source == source)
                and _canonical_url(job.url) == target
            ):
                return job
        return None

    def claim_resumable(self, max_attempts: int = 2) -> List[str]:
        """服务启动时调用：把中断的（queued/running）任务重新排上。

        running 状态意味着上次是被强杀/崩溃打断的——回到 queued 并计入一次尝试，
        超过 ``max_attempts`` 的任务不再自动重试，改为失败并留下原因。
        queued 任务只是还排在队里、从没开始跑，重排不计入尝试：否则服务重启两次
        就会把没跑过的任务误判成「多次仍未完成」。
        """
        resumed: List[str] = []
        now = _now()
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT * FROM crawl_jobs WHERE status IN (?, ?) ORDER BY created_at ASC",
                JobStatus.ACTIVE,
            ).fetchall()
            for row in rows:
                job = self._job_from_row(row)
                if job is None:
                    continue
                if job.status == JobStatus.queued:
                    db.execute(
                        "UPDATE crawl_jobs SET message=?, updated_at=? WHERE job_id=?",
                        ("服务重启后继续", now, job.job_id),
                    )
                    resumed.append(job.job_id)
                    continue
                # 强杀时可能还没记下最后一条回执；已确认的保留，缺失的绝不猜测。
                db.execute(
                    "UPDATE crawl_jobs SET submission_unknown=1 WHERE job_id=?", (job.job_id,)
                )
                if job.attempts >= max_attempts:
                    db.execute(
                        "UPDATE crawl_jobs SET status=?, reason=?, message=?, finished_at=?, "
                        "updated_at=? WHERE job_id=?",
                        (
                            JobStatus.error,
                            "服务重启多次仍未完成，已停止自动重试",
                            "需要手动重试",
                            now,
                            now,
                            job.job_id,
                        ),
                    )
                    continue
                db.execute(
                    "UPDATE crawl_jobs SET status=?, attempts=attempts+1, message=?, "
                    "updated_at=? WHERE job_id=?",
                    (JobStatus.queued, "服务重启后继续", now, job.job_id),
                )
                resumed.append(job.job_id)
            db.commit()
        return resumed

    def counts(self) -> dict:
        with self._lock, self._connect() as db:
            rows = db.execute("SELECT status, COUNT(*) FROM crawl_jobs GROUP BY status").fetchall()
        by_status = {row[0]: row[1] for row in rows}
        return {
            "total": sum(by_status.values()),
            "queued": by_status.get(JobStatus.queued, 0),
            "running": by_status.get(JobStatus.running, 0),
            "done": by_status.get(JobStatus.done, 0),
            "error": by_status.get(JobStatus.error, 0),
        }

    # ── ingest_events ─────────────────────

    def get_event(self, event_id: str) -> Optional[IngestRecord]:
        if not event_id:
            return None
        with self._lock, self._connect() as db:
            row = db.execute(
                "SELECT * FROM ingest_events WHERE event_id = ?", (event_id,)
            ).fetchone()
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

    def record_event(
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
        with self._lock, self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO ingest_events "
                "(event_id, kind, value_hash, status, item_id, job_id, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.event_id,
                    record.kind,
                    record.value_hash,
                    record.status,
                    record.item_id,
                    record.job_id,
                    record.reason,
                    record.created_at,
                ),
            )
            db.commit()
        self._maybe_prune()
        return record

    def _maybe_prune(self) -> None:
        self._writes_since_prune += 1
        if self._writes_since_prune < self._PRUNE_EVERY:
            return
        self._writes_since_prune = 0
        try:
            self.prune()
        except Exception:
            log.warning("清理历史事件/任务失败", exc_info=True)

    def prune(self) -> None:
        """只留最近的 N 条上报事件和 N 个任务（常驻服务的表需要上限）。"""
        with self._lock, self._connect() as db:
            db.execute(
                "DELETE FROM ingest_events WHERE event_id NOT IN "
                "(SELECT event_id FROM ingest_events ORDER BY created_at DESC LIMIT ?)",
                (self.MAX_EVENTS,),
            )
            # 排队/进行中的任务不参与「最新 N 条」清理：删掉它等于让 /api/v1/jobs
            # 里没有这条、find_active_by_url 认不回来（同一网址会重复建任务），跑完时
            # update() 也找不到行，结束状态直接丢。
            db.execute(
                "DELETE FROM crawl_jobs WHERE status NOT IN (?, ?) AND job_id NOT IN "
                "(SELECT job_id FROM crawl_jobs ORDER BY created_at DESC LIMIT ?)",
                (JobStatus.queued, JobStatus.running, self.MAX_JOBS),
            )
            # 但卡死的排队任务也不能无限攒着（没人跑就一直排队）：超过保留期的照删。
            cutoff = iso_utc(utc_now() - timedelta(days=self.QUEUED_RETENTION_DAYS))
            db.execute(
                "DELETE FROM crawl_jobs WHERE status = ? AND created_at < ?",
                (JobStatus.queued, cutoff),
            )
            db.commit()

    def last_event_at(self) -> Optional[str]:
        with self._lock, self._connect() as db:
            row = db.execute("SELECT MAX(created_at) FROM ingest_events").fetchone()
        return row[0] if row else None

    def recent_events(self, limit: int = 10) -> List[IngestRecord]:
        limit = max(0, min(int(limit), 100))
        if limit == 0:
            return []
        with self._lock, self._connect() as db:
            rows = db.execute(
                "SELECT * FROM ingest_events ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            IngestRecord(
                event_id=row["event_id"],
                kind=row["kind"],
                value_hash=row["value_hash"],
                status=row["status"],
                item_id=row["item_id"],
                job_id=row["job_id"],
                reason=row["reason"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    # ── 行 ↔ 对象 ─────────────────────────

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
    def _job_from_row(cls, row: sqlite3.Row | None) -> Optional[CrawlJob]:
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
                not isinstance(value, str) or normalize_infohash(value) != value for value in hashes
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


class AsyncJobStore:
    """``JobStore`` 的异步外壳：SQLite 读写丢到线程池，事件循环只等服务。

    同步查询接口（``JobStore.list`` 等）留给路由层的同步调用；async 代码里的每一次
    写库都必须经过这里，否则一次落盘就会卡住同一条 loop 上的 qB 同步与 WS 推送。
    """

    def __init__(self, backend: JobStore):
        self._backend = backend

    async def _invoke(self, operation: Callable[..., Any], /, *args, **kwargs) -> Any:
        if getattr(self._backend, "blocks_event_loop", False):
            return await asyncio.to_thread(operation, *args, **kwargs)
        return operation(*args, **kwargs)

    async def create(self, job: CrawlJob) -> CrawlJob:
        return await self._invoke(self._backend.create, job)

    async def get(self, job_id: str) -> Optional[CrawlJob]:
        return await self._invoke(self._backend.get, job_id)

    async def update(self, job_id: str, **fields) -> Optional[CrawlJob]:
        return await self._invoke(self._backend.update, job_id, **fields)

    async def list(self, limit: int = 20, status: Optional[str] = None) -> List[CrawlJob]:
        return await self._invoke(self._backend.list, limit=limit, status=status)

    async def find_active_by_url(
        self, url: str, *, source: Optional[str] = None
    ) -> Optional[CrawlJob]:
        return await self._invoke(self._backend.find_active_by_url, url, source=source)

    async def claim_resumable(self, max_attempts: int = 2) -> List[str]:
        return await self._invoke(self._backend.claim_resumable, max_attempts=max_attempts)

    async def counts(self) -> dict:
        return await self._invoke(self._backend.counts)

    async def get_event(self, event_id: str) -> Optional[IngestRecord]:
        return await self._invoke(self._backend.get_event, event_id)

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
        return await self._invoke(
            self._backend.record_event,
            event_id=event_id,
            kind=kind,
            value_hash=value_hash,
            status=status,
            item_id=item_id,
            job_id=job_id,
            reason=reason,
        )

    async def last_event_at(self) -> Optional[str]:
        return await self._invoke(self._backend.last_event_at)

    async def recent_events(self, limit: int = 10) -> List[IngestRecord]:
        return await self._invoke(self._backend.recent_events, limit)
