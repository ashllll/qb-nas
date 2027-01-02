"""IngestService — Mac 上报的入口，也是「网址 → 磁力」任务的执行者。

职责边界：
1. 磁力：解析 → 归一化 infohash → 按 infohash 去重 → 走现有分类规则链 → 写 SQLite 资源库。
   ``source=mac`` 再经现有管道的提交前分类与下载；网页默认只入库。
2. 网址：URL 安全校验 → 落持久化抓取任务 → 消费 ``MagnetCrawler.crawl`` 事件流，
   边找到边入库、边分类；批量合并进度写库（250ms 节流 + 首条/出错/终态必落盘），消除 O(N²) 写放大。
3. 幂等：``event_id`` 重复不再处理；同网址已有活跃任务时复用，不重复抓。
4. 续跑：重启后 ``resume_pending()`` 把中断任务重新排上。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from typing import TYPE_CHECKING, Optional
from urllib.parse import unquote, urljoin, urlsplit
from weakref import WeakValueDictionary

import httpx

from magnet_harvester.bus import Event, EventType, MessageBus
from magnet_harvester.classifier.local_classifier import LocalClassifier
from magnet_harvester.config import settings
from magnet_harvester.jobs import CrawlJob, JobStatus, JobStore
from magnet_harvester.magnet_parser import parse_magnet
from magnet_harvester.magnet_sources import is_resolution_allowed
from magnet_harvester.models import IngestKind, IngestRequest, MagnetItem, TaskStatus
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import ClassificationTransitions, DiscoveryTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.infohash import normalize_infohash
from magnet_harvester.utils.timeutil import iso_utc, utc_now
from magnet_harvester.utils.torrent import MAX_TORRENT_BYTES, torrent_to_magnet
from magnet_harvester.utils.url_validator import (
    CrawlTargetAdmission,
    URLValidationError,
    sanitize_detail_url,
    validate_crawl_url,
    validate_httpx_response_peer,
)

if TYPE_CHECKING:
    from magnet_harvester.pipeline import HarvestPipeline

log = logging.getLogger(__name__)

_MAX_JOB_ERRORS = 20
_JOB_FLUSH_INTERVAL_SEC = 0.25


class _ItemDownloadError(RuntimeError):
    """内部信号：单条自动下载失败（记录错误并继续整轮抓取，不掩盖回执落盘）。"""

    def __init__(self, message: str, *, added: bool = False) -> None:
        super().__init__(message)
        self.added = added


class IngestService:
    """上报入口 + 抓取任务执行器。"""

    def __init__(
        self,
        *,
        store: ItemStore,
        jobs: JobStore,
        classifier: LocalClassifier,
        crawler,
        bus: MessageBus,
        discovery: DiscoveryTransitions,
        classification: ClassificationTransitions,
        task_manager: BGTaskManager | None = None,
        pipeline: HarvestPipeline | None = None,
        job_depth: int = 2,
        job_concurrency: int = 2,
        max_attempts: int = 2,
    ):
        self._store = store
        self._jobs = jobs
        self._classifier = classifier
        self._crawler = crawler
        self._bus = bus
        self._discovery = discovery
        self._classification = classification
        self._task_manager = task_manager
        self._pipeline = pipeline
        self._job_depth = max(1, int(job_depth))
        self._max_attempts = max(1, int(max_attempts))
        self._semaphore = asyncio.Semaphore(max(1, int(job_concurrency)))
        self._running: dict[str, asyncio.Task] = {}
        self._event_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._job_create_lock = asyncio.Lock()
        self._item_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    # ── 上报入口 ──────────────────────────

    async def handle_event(self, req: IngestRequest, *, source: str = "mac") -> dict:
        event_id = req.event_id or uuid.uuid4().hex
        value_hash = hashlib.sha256(req.value.encode("utf-8", "replace")).hexdigest()[:16]

        lock = self._event_locks.setdefault(event_id, asyncio.Lock())
        async with lock:
            response = await self._handle_event_once(
                req, event_id=event_id, value_hash=value_hash, source=source
            )
            item_id = response.get("item_id") if response.get("ok") else None
            item = await self._store.get(item_id) if item_id else None
            response["download_status"] = item.status.value if item else None
            return response

    async def _handle_event_once(
        self,
        req: IngestRequest,
        *,
        event_id: str,
        value_hash: str,
        source: str,
    ) -> dict:
        previous = await self._jobs.get_event(event_id)
        if previous is not None:
            if previous.value_hash and previous.value_hash != value_hash:
                log.warning(
                    "event_id 重复但内容不同，拒绝处理：event_id=%s kind=%s",
                    event_id,
                    req.kind.value,
                )
                return {
                    "ok": False,
                    "status": "rejected",
                    "reason": "同一 event_id 已用于另一条上报（客户端事件号重复），本次内容未处理",
                    "event_id": event_id,
                }
            response = previous.as_response()
            response["ok"] = previous.status not in {"rejected", "error"}
            if previous.status == "accepted":
                response["status"] = "duplicate"
                response["reason"] = "同一 event_id 已处理过（幂等忽略）"
            return response

        if req.kind == IngestKind.magnet:
            result = await self.ingest_magnet_text(req.value, source=source, batch_id=event_id)
        elif req.kind == IngestKind.torrent_url:
            result = await self.ingest_torrent_url(req.value, source=source, batch_id=event_id)
        else:
            result = await self.ingest_url(req.value, source=source, batch_id=event_id)

        await self._jobs.record_event(
            event_id=event_id,
            kind=req.kind.value,
            value_hash=value_hash,
            status=result.get("status", "rejected"),
            item_id=result.get("item_id") or "",
            job_id=result.get("job_id") or "",
            reason=result.get("reason") or "",
        )
        response = dict(result)
        response["event_id"] = event_id
        await self._bus.emit(
            Event(
                EventType.INGEST_RECEIVED,
                {
                    "event_id": event_id,
                    "kind": req.kind.value,
                    "status": response.get("status", ""),
                    "reason": response.get("reason") or "",
                    "item_id": response.get("item_id"),
                    "job_id": response.get("job_id"),
                    "device": req.device or "",
                    "created_at": utc_now().isoformat(),
                },
            )
        )
        return response

    async def ingest_magnet_text(
        self,
        value: str,
        *,
        source: str = "mac",
        batch_id: Optional[str] = None,
        source_url: str = "",
        enforce_resolution: bool = True,
    ) -> dict:
        """磁力入库分类；Mac 来源等待现有下载管道提交，其他来源只入库。"""
        parsed = parse_magnet(value)
        if parsed is None:
            return {"ok": False, "status": "rejected", "reason": "不是有效的磁力链接（缺少 btih）"}

        normalized = normalize_infohash(parsed.get("hash"))
        if not normalized:
            return {
                "ok": False,
                "status": "rejected",
                "reason": "无法识别的 infohash（既不是 40 位 hex 也不是 32 位 base32）",
            }

        name = parsed.get("name") or f"Unknown_{normalized[:8]}"
        if (
            source == "mac"
            and enforce_resolution
            and not is_resolution_allowed(name, settings.crawler.allowed_resolutions)
        ):
            markers = "、".join(settings.crawler.allowed_resolutions) or "4K"
            return {
                "ok": False,
                "status": "rejected",
                "reason": f"仅接收 4K 资源（标题需含 {markers}），已忽略",
            }

        item = MagnetItem(
            hash=normalized,
            name=name,
            magnet=parsed.get("magnet") or value.strip(),
            size=parsed.get("size"),
            source_url=source_url,
            batch_id=batch_id,
            source_kind=f"{source}_magnet",
            status=TaskStatus.pending,
        )
        added = await self._process_item(item, source=source)
        return {
            "ok": True,
            "status": "accepted" if added else "duplicate",
            "item_id": normalized,
            "reason": "" if added else "库里已有同一 infohash",
        }

    async def _process_item(self, item: MagnetItem, *, source: str) -> bool:
        lock = self._item_locks.setdefault(item.hash, asyncio.Lock())
        async with lock:
            added = await self._discovery.found(item)
            if added:
                await self._classify_one(item.hash, item.name)
            current = await self._store.get(item.hash)
            if (
                source == "mac"
                and current is not None
                and current.status in {TaskStatus.pending, TaskStatus.error}
            ):
                try:
                    await self._download_one(item.hash)
                except Exception as exc:
                    raise _ItemDownloadError(str(exc) or type(exc).__name__, added=added) from exc
            return added

    async def _download_one(self, hash_key: str) -> None:
        if self._pipeline is None:
            raise RuntimeError("下载服务未就绪")
        await self._pipeline.download([hash_key])
        item = await self._store.get(hash_key)
        if item is None or item.status not in {
            TaskStatus.queued,
            TaskStatus.downloading,
            TaskStatus.paused,
            TaskStatus.success,
        }:
            raise RuntimeError((item.error_msg if item else None) or "自动下载未能提交")

    async def ingest_torrent_bytes(
        self,
        data: bytes,
        *,
        source: str = "ui",
        batch_id: Optional[str] = None,
        source_url: str = "",
    ) -> dict:
        try:
            magnet = await asyncio.to_thread(torrent_to_magnet, data)
        except ValueError as exc:
            return {"ok": False, "status": "rejected", "reason": str(exc)}
        return await self.ingest_magnet_text(
            magnet,
            source=source,
            batch_id=batch_id,
            source_url=source_url,
            enforce_resolution=False,
        )

    async def ingest_torrent_url(
        self,
        url: str,
        *,
        source: str = "ui",
        batch_id: Optional[str] = None,
    ) -> dict:
        """有限取回 torrent；每一跳先校验，绝不把种子 URL 当下载内容提交。"""
        admission = CrawlTargetAdmission(allow_fake_ip=settings.CRAWLER_ALLOW_FAKE_IP)
        current = url.strip()
        proxy = settings.CRAWLER_EGRESS_PROXY.strip() or None
        try:
            async with asyncio.timeout(45):
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    timeout=15,
                    trust_env=False,
                    proxy=proxy,
                ) as client:
                    for hop in range(6):
                        current = await admission.admit(current)
                        async with client.stream(
                            "GET",
                            current,
                            headers={"Accept-Encoding": "identity"},
                        ) as response:
                            validate_httpx_response_peer(
                                response, admission, using_proxy=bool(proxy)
                            )
                            if response.status_code in {301, 302, 303, 307, 308}:
                                location = response.headers.get("location")
                                if not location or hop == 5:
                                    raise ValueError("种子链接重定向过多或缺少目标")
                                current = urljoin(current, location)
                                continue
                            response.raise_for_status()
                            data = bytearray()
                            async for chunk in response.aiter_bytes(chunk_size=65536):
                                if len(data) + len(chunk) > MAX_TORRENT_BYTES:
                                    raise ValueError("种子文件超过 4 MiB 限制")
                                data.extend(chunk)
                            break
        except (URLValidationError, ValueError) as exc:
            return {"ok": False, "status": "rejected", "reason": str(exc)}
        except (httpx.HTTPError, TimeoutError):
            return {
                "ok": False,
                "status": "rejected",
                "reason": "无法取回种子文件（网络或 HTTP 错误）",
            }
        return await self.ingest_torrent_bytes(
            bytes(data), source=source, batch_id=batch_id, source_url=url
        )

    async def ingest_url(
        self,
        url: str,
        *,
        source: str = "mac",
        batch_id: Optional[str] = None,
        depth: Optional[int] = None,
        auto_start: bool = True,
    ) -> dict:
        url = (url or "").strip()
        if not url:
            return {"ok": False, "status": "rejected", "reason": "网址为空"}
        try:
            validate_crawl_url(url, allow_fake_ip=settings.CRAWLER_ALLOW_FAKE_IP)
        except URLValidationError as exc:
            return {"ok": False, "status": "rejected", "reason": f"不安全的网址：{exc}"}

        if unquote(urlsplit(url).path).lower().endswith(".torrent"):
            return await self.ingest_torrent_url(url, source=source, batch_id=batch_id)

        async with self._job_create_lock:
            active = await self._jobs.find_active_by_url(url, source=source)
            if active is not None:
                return {
                    "ok": True,
                    "status": "accepted",
                    "job_id": active.job_id,
                    "reason": "该网址正在抓取，复用同一任务",
                }
            job = CrawlJob(
                job_id=uuid.uuid4().hex,
                batch_id=batch_id or uuid.uuid4().hex,
                url=url,
                depth=max(1, min(int(depth or self._job_depth), self._max_depth())),
                status=JobStatus.queued,
                source=source,
                message="等待抓取",
                submission_unknown=False,
            )
            await self._jobs.create(job)
        await self._emit_job(job)
        if auto_start and not self.start_job(job.job_id):
            return {
                "ok": False,
                "status": "error",
                "job_id": job.job_id,
                "reason": "任务已排队，但后台执行器没能启动，稍后可在任务列表里重试",
            }
        return {"ok": True, "status": "accepted", "job_id": job.job_id, "reason": ""}

    # ── 任务执行 ──────────────────────────

    def start_job(self, job_id: str) -> bool:
        if job_id in self._running and not self._running[job_id].done():
            return False
        if self._task_manager is None:
            log.warning("task_manager 未配置，无法启动抓取任务 %s", job_id)
            return False
        try:
            task = BGTaskManager.spawn(
                self._run_job(job_id), task_manager=self._task_manager, name=f"crawl-job:{job_id}"
            )
        except RuntimeError as exc:
            log.warning("无法启动抓取任务 %s: %s", job_id, exc)
            return False
        self._running[job_id] = task
        return True

    async def resume_pending(self) -> int:
        try:
            job_ids = await self._jobs.claim_resumable(max_attempts=self._max_attempts)
        except Exception:
            log.exception("读取待续跑任务失败")
            return 0
        started = sum(1 for jid in job_ids if self.start_job(jid))
        if started:
            log.info("续跑 %d 个未完成的抓取任务", started)
        return started

    async def shutdown(self) -> None:
        pending = [task for task in self._running.values() if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._running.clear()

    async def retry_job(self, job_id: str) -> dict:
        update_guard = getattr(self._jobs, "update_if_not_active", None)
        if callable(update_guard):
            updated = await update_guard(
                job_id,
                status=JobStatus.queued,
                reason="",
                message="重新抓取",
                attempts=0,
                finished_at="",
            )
            if updated is None:
                existing = await self._jobs.get(job_id)
                if existing is None:
                    return {"ok": False, "status": "rejected", "reason": "任务不存在"}
                return {
                    "ok": False,
                    "status": "conflict",
                    "job_id": job_id,
                    "reason": "任务正在运行或排队中，无法重复重试",
                }
        else:
            job = await self._jobs.get(job_id)
            if job is None:
                return {"ok": False, "status": "rejected", "reason": "任务不存在"}
            if job.status in JobStatus.ACTIVE:
                return {
                    "ok": False,
                    "status": "conflict",
                    "job_id": job_id,
                    "reason": "任务正在运行或排队中，无法重复重试",
                }
            updated = await self._jobs.update(
                job_id,
                status=JobStatus.queued,
                reason="",
                message="重新抓取",
                attempts=0,
                finished_at="",
            )
            if updated is None:
                return {"ok": False, "status": "rejected", "reason": "任务不存在"}

        await self._emit_job(updated)
        if not self.start_job(job_id):
            return {
                "ok": False,
                "status": "error",
                "job_id": job_id,
                "reason": "任务已重新排队，但后台执行器没能启动，稍后再试",
            }
        return {"ok": True, "status": "accepted", "job_id": job_id, "reason": "已重新排队"}

    async def _run_job(self, job_id: str) -> None:
        try:
            await self._run_job_inner(job_id)
        finally:
            self._running.pop(job_id, None)

    async def _run_job_inner(self, job_id: str) -> None:
        job = await self._jobs.get(job_id)
        if job is None or job.status == JobStatus.running:
            return

        async with self._semaphore:
            started_wall = time.monotonic()
            job = (
                await self._jobs.update(
                    job_id,
                    status=JobStatus.running,
                    started_at=iso_utc(utc_now()),
                    reason="",
                    message="正在找磁力…",
                    finished_at="",
                )
                or job
            )
            await self._emit_job(job)

            counters = {"found": 0, "added": 0, "duplicates": 0, "pages": 0}
            errors: list[dict] = []
            submitted_list = list(job.submitted_hashes)
            submitted_set = set(submitted_list)
            submitted_dirty = False
            first_item_ms: Optional[int] = None
            browser_used = False
            fatal = ""
            item_download_error = ""
            last_flush = 0.0

            async def _flush_progress(*, force: bool = False, extra: dict | None = None) -> None:
                nonlocal job, last_flush, submitted_dirty
                now_mono = time.monotonic()
                if (
                    not force
                    and not submitted_dirty
                    and (now_mono - last_flush) < _JOB_FLUSH_INTERVAL_SEC
                ):
                    return
                fields: dict = {
                    **counters,
                    "first_item_ms": first_item_ms,
                    "message": f"已收到 {counters['added']} 条",
                }
                if submitted_dirty:
                    fields["submitted_hashes"] = list(submitted_list)
                if extra:
                    fields.update(extra)
                updated = await self._jobs.update(job_id, **fields)
                if updated is not None:
                    job = updated
                    await self._emit_job(job)
                submitted_dirty = False
                last_flush = now_mono

            try:
                depth = max(1, min(int(job.depth or self._job_depth), self._max_depth()))
                async for msg in self._crawler.crawl(job.url, depth=depth):
                    kind = msg.get("type")
                    if kind == "found":
                        err_text = ""
                        try:
                            outcome, submitted_h = await self._handle_found(
                                job, msg.get("item") or {}
                            )
                        except _ItemDownloadError as exc:
                            log.warning("单条磁力下载失败（继续整轮抓取）job=%s: %s", job_id, exc)
                            err_text = str(exc) or type(exc).__name__
                            item_download_error = item_download_error or err_text
                            errors.append({"msg": err_text, "url": job.url, "reason": err_text})
                            if len(errors) > _MAX_JOB_ERRORS:
                                del errors[: len(errors) - _MAX_JOB_ERRORS]
                            outcome = "added" if exc.added else "duplicate"
                            submitted_h = None

                        counters["found"] += 1
                        is_first = False
                        if outcome == "added":
                            counters["added"] += 1
                            if first_item_ms is None:
                                first_item_ms = int((time.monotonic() - started_wall) * 1000)
                                is_first = True
                        else:
                            counters["duplicates"] += 1
                        if submitted_h and submitted_h not in submitted_set:
                            submitted_set.add(submitted_h)
                            submitted_list.append(submitted_h)
                            submitted_dirty = True
                        if err_text:
                            await _flush_progress(
                                force=True, extra={"errors": errors, "reason": err_text}
                            )
                        else:
                            await _flush_progress(force=is_first)
                    elif kind == "progress":
                        metrics = msg.get("metrics") or {}
                        if isinstance(metrics, dict):
                            if metrics.get("pages_crawled"):
                                counters["pages"] = int(metrics["pages_crawled"])
                            if metrics.get("browser_used"):
                                browser_used = True
                        counters["pages"] = max(counters["pages"], int(msg.get("pages") or 0))
                        await _flush_progress()
                    elif kind == "error":
                        entry = {
                            "msg": str(msg.get("msg") or msg.get("message") or "抓取出错"),
                            "url": str(msg.get("url") or ""),
                            "reason": self._normalize_reason(
                                msg.get("reason"),
                                str(msg.get("msg") or msg.get("message") or ""),
                            ),
                        }
                        errors.append(entry)
                        if len(errors) > _MAX_JOB_ERRORS:
                            del errors[: len(errors) - _MAX_JOB_ERRORS]
                        await _flush_progress(
                            force=True, extra={"errors": errors, "reason": entry["reason"]}
                        )
                    elif kind == "done":
                        done_metrics = msg.get("metrics") or {}
                        counters["pages"] = max(
                            counters["pages"], int(done_metrics.get("pages_crawled") or 0)
                        )
                        if done_metrics.get("browser_used"):
                            browser_used = True
            except asyncio.CancelledError:
                cancel_fields = {
                    "status": JobStatus.queued,
                    "attempts": int(job.attempts or 0) + 1,
                    "message": "服务关闭，重启后继续",
                    "submission_unknown": True,
                    **counters,
                }
                if submitted_dirty:
                    try:
                        await asyncio.shield(
                            self._jobs.update(
                                job_id, submitted_hashes=submitted_list, **cancel_fields
                            )
                        )
                    except (Exception, asyncio.CancelledError):
                        await asyncio.shield(self._jobs.update(job_id, **cancel_fields))
                else:
                    await asyncio.shield(self._jobs.update(job_id, **cancel_fields))
                raise
            except Exception as exc:
                log.exception("抓取任务异常 job=%s url=%s", job_id, job.url)
                fatal = f"抓取过程异常：{exc}"
            finally:
                elapsed_ms = int((time.monotonic() - started_wall) * 1000)

            common_final = {
                "elapsed_ms": elapsed_ms,
                "first_item_ms": first_item_ms,
                "browser_used": browser_used,
                "errors": errors,
                "finished_at": iso_utc(utc_now()),
                **counters,
            }
            if fatal or item_download_error:
                err_fields = {
                    "status": JobStatus.error,
                    "reason": fatal or item_download_error,
                    "message": "抓取失败",
                    "submission_unknown": job.submission_unknown or bool(fatal),
                    **common_final,
                }
                if submitted_dirty:
                    try:
                        final = await self._jobs.update(
                            job_id, submitted_hashes=submitted_list, **err_fields
                        )
                    except Exception:
                        err_fields["submission_unknown"] = True
                        final = await self._jobs.update(job_id, **err_fields)
                else:
                    final = await self._jobs.update(job_id, **err_fields)
            else:
                if submitted_dirty:
                    common_final["submitted_hashes"] = submitted_list
                reason = (
                    ""
                    if counters["found"] > 0
                    else (errors[-1]["reason"] if errors else "no_magnet")
                )
                final = await self._jobs.update(
                    job_id,
                    status=JobStatus.done,
                    reason=reason,
                    message="",
                    **common_final,
                )
            if final is not None:
                await self._emit_job(final)

    async def _handle_found(self, job: CrawlJob, raw: dict) -> tuple[str, str | None]:
        """处理一条 found 事件：归一化、去重、入库、即时分类。返回 (added/duplicate, confirmed_hash)。"""
        normalized = normalize_infohash(raw.get("hash"))
        if not normalized:
            log.warning("抓到无法识别的 infohash，跳过：%s", str(raw)[:200])
            return "duplicate", None

        raw_detail_url = str(raw.get("detail_url") or "").strip()
        page_url = str(raw.get("source_url") or "").strip()
        if not raw_detail_url and page_url and page_url != job.url:
            raw_detail_url = page_url
        detail_url = sanitize_detail_url(raw_detail_url)
        if raw_detail_url and detail_url is None:
            log.warning("拦截不安全或无效的 detail_url: %s", raw_detail_url[:120])

        item = MagnetItem(
            hash=normalized,
            name=str(raw.get("name") or f"Unknown_{normalized[:8]}"),
            magnet=str(raw.get("magnet") or f"magnet:?xt=urn:btih:{normalized}"),
            size=raw.get("size"),
            source_url=job.url,
            detail_url=detail_url,
            batch_id=job.batch_id,
            source_kind=f"{job.source}_url" if job.source else "crawl",
            status=TaskStatus.pending,
        )
        added = await self._process_item(item, source=job.source)
        current = await self._store.get(normalized)
        submitted_h = (
            normalized
            if current is not None
            and current.status
            in {
                TaskStatus.queued,
                TaskStatus.downloading,
                TaskStatus.paused,
                TaskStatus.success,
            }
            else None
        )
        return ("added" if added else "duplicate"), submitted_h

    async def _classify_one(self, hash_key: str, name: str) -> None:
        """单条即时分类（微秒级纯本地规则，直接内联免线程切换开销）。"""
        try:
            if not await self._classification.started(hash_key):
                raise RuntimeError("条目当前状态不可分类")
            result = self._classifier.classify_one(name)
            category = result.get("category") if isinstance(result, dict) else None
            if not isinstance(category, str) or not category.strip():
                raise ValueError("分类结果缺少 category")
            if await self._classification.classified(hash_key, result) is None:
                raise RuntimeError("分类结果未能保存")
        except (Exception, asyncio.CancelledError) as exc:
            log.warning("分类失败 hash=%s: %s", hash_key, exc)
            await asyncio.shield(
                self._classification.failed(hash_key, f"分类失败：{exc or '已取消'}")
            )
            raise

    # ── 任务查询与快照 ──────────────────────

    async def list_jobs(self, *, limit: int = 20, status: Optional[str] = None) -> list[dict]:
        return [job.as_dict() for job in await self._jobs.list(limit=limit, status=status)]

    async def job_counts(self) -> dict:
        return await self._jobs.counts()

    async def get_job(self, job_id: str) -> Optional[dict]:
        job = await self._jobs.get(job_id)
        return job.as_dict() if job is not None else None

    async def status_snapshot(self, *, jobs_limit: int = 10) -> dict:
        counts, jobs, events, last_at = await self._jobs.status_snapshot(
            job_limit=jobs_limit, event_limit=8
        )
        try:
            recent_items = [item.model_dump() for item in await self._store.recent(5)]
        except Exception:
            recent_items = []
        for payload in recent_items:
            payload["status"] = (
                payload["status"].value
                if isinstance(payload["status"], TaskStatus)
                else payload["status"]
            )
        return {
            "ok": True,
            "last_event_at": last_at,
            "jobs": [job.as_dict() for job in jobs],
            "job_counts": counts,
            "recent_items": recent_items,
            "recent_events": [
                {
                    "event_id": r.event_id,
                    "kind": r.kind,
                    "status": r.status,
                    "item_id": r.item_id,
                    "job_id": r.job_id,
                    "reason": r.reason,
                    "created_at": r.created_at,
                }
                for r in events
            ],
        }

    def _max_depth(self) -> int:
        try:
            return max(1, int(self._crawler.max_depth))
        except Exception:
            return self._job_depth

    @classmethod
    def _normalize_reason(cls, reason, message: str = "") -> str:
        text = str(reason or "").strip()
        if text:
            return text
        lowered = (message or "").lower()
        if "blocked" in lowered or "403" in lowered or "just a moment" in lowered:
            return "blocked"
        if "timeout" in lowered or "超时" in lowered:
            return "timeout"
        return "crawl_error"

    async def _emit_job(self, job: CrawlJob) -> None:
        try:
            await self._bus.emit(Event(EventType.JOB_UPDATED, job.as_dict()))
        except Exception:
            log.debug("任务事件发送失败 job=%s", job.job_id, exc_info=True)
