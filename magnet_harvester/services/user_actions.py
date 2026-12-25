"""Shared user action execution for HTTP routes and agent tools."""

from __future__ import annotations

import asyncio
import logging
from weakref import WeakValueDictionary

from magnet_harvester.context.app_context import BackgroundTaskSpawner, StatsTracker
from magnet_harvester.models import (
    MAX_BATCH_DOWNLOAD,
    MAX_BATCH_RECLASSIFY,
    ItemFilter,
    MagnetItem,
    TaskStatus,
)
from magnet_harvester.pipeline import PipelineProtocol
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import ClassificationTransitions, DiscoveryTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.infohash import normalize_infohash

log = logging.getLogger(__name__)


class BatchLimitExceededError(ValueError):
    """按筛选条件批量下载命中数超过单次硬上限（保护 fnOS aria2bridge）。"""

    def __init__(self, matched_count: int, max_batch: int = MAX_BATCH_DOWNLOAD):
        self.matched_count = matched_count
        self.max_batch = max_batch
        super().__init__(
            f"当前筛选命中 {matched_count} 条可下载资源，超过单次批量上限 {max_batch} 条"
        )


class UserActionExecutor:
    """Executes shared user actions behind one interface."""

    def __init__(
        self,
        store: ItemStore,
        pipeline: PipelineProtocol | None,
        task_manager: BackgroundTaskSpawner | None,
        discovery: DiscoveryTransitions,
        classification: ClassificationTransitions,
        stats: StatsTracker | None = None,
    ):
        self._store = store
        self._pipeline = pipeline
        self._task_manager = task_manager
        self._discovery = discovery
        self._classification = classification
        self._stats = stats
        self._download_lock = asyncio.Lock()
        self._in_flight_downloads: set[str] = set()
        self._hash_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _spawn(self, coro, *, name: str) -> bool:
        if self._task_manager is None:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            log.warning("task_manager 未配置，跳过后台任务: %s", name)
            return False
        try:
            BGTaskManager.spawn(coro, task_manager=self._task_manager, name=name)
            return True
        except RuntimeError as e:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            log.warning("无法创建后台任务 %s: %s", name, e)
            return False

    async def start_crawl(self, url: str, *, depth: int = 1, auto_download: bool = False) -> dict:
        if self._pipeline is None:
            return {"status": "error", "reason": "pipeline unavailable"}

        result = await self._pipeline.start_crawl(
            url,
            depth=depth,
            auto_download=auto_download,
        )
        if result.get("status") == "started" and self._stats is not None:
            self._stats.record_crawl()
        return result

    async def download(self, hashes: list[str], *, task_name: str = "download_selected") -> dict:
        if self._pipeline is None:
            return {"status": "error", "reason": "pipeline unavailable"}

        # 原子抢占 + 在途去重：杜绝快速双击同一条目重复计数 stats.record_download() 或双倍派发。
        hashes = list(dict.fromkeys(normalize_infohash(h) or h for h in hashes))
        eligible: list[str] = []
        skipped = 0
        async with self._download_lock:
            stored = await self._store.get_many(hashes)
            for h in hashes:
                item = stored.get(h)
                if (
                    h not in self._in_flight_downloads
                    and item is not None
                    and item.status in {TaskStatus.pending, TaskStatus.error}
                ):
                    eligible.append(h)
                else:
                    skipped += 1

            if not eligible:
                return {
                    "status": "skipped",
                    "count": 0,
                    "skipped": skipped,
                    "reason": "所选条目均已在下载队列或状态不可提交",
                }

            self._in_flight_downloads.update(eligible)
            download_coro = self._pipeline.download(eligible)

            async def _run_guarded(batch: list[str], coro) -> None:
                try:
                    await coro
                finally:
                    for item_hash in batch:
                        self._in_flight_downloads.discard(item_hash)

            if not self._spawn(_run_guarded(list(eligible), download_coro), name=task_name):
                close = getattr(download_coro, "close", None)
                if close is not None:
                    close()
                for item_hash in eligible:
                    self._in_flight_downloads.discard(item_hash)
                return {"status": "error", "reason": "task manager unavailable"}
            if self._stats is not None:
                self._stats.record_download()
        return {"status": "started", "count": len(eligible), "skipped": skipped}

    async def download_filtered(
        self,
        item_filter: ItemFilter,
        *,
        task_name: str = "download_filtered",
    ) -> dict:
        """按服务端筛选条件批量下载：先与 {pending, error} 求交集，再强加 500 条硬上限。"""
        if self._pipeline is None:
            return {"status": "error", "reason": "pipeline unavailable"}
        matched_total, hashes, _ = await self._store.query_filtered_hashes(
            category=item_filter.category,
            status_bucket=item_filter.status_bucket,
            q=item_filter.q,
            allowed_statuses={TaskStatus.pending.value, TaskStatus.error.value},
            limit=MAX_BATCH_DOWNLOAD,
        )
        if matched_total > MAX_BATCH_DOWNLOAD:
            raise BatchLimitExceededError(matched_total, MAX_BATCH_DOWNLOAD)
        if not hashes:
            return {
                "status": "skipped",
                "count": 0,
                "skipped": 0,
                "reason": "当前筛选条件下没有可提交的待下载资源",
            }
        return await self.download(hashes, task_name=task_name)

    async def download_pending(self) -> dict:
        pending = await self._store.get_pending()
        hashes = [item.hash for item in pending]
        return await self.download(hashes, task_name="download_batch")

    async def ingest(
        self,
        items: list[MagnetItem],
        *,
        auto_download: bool = False,
    ) -> list[str]:
        """统一摄取来源条目，并通过受管任务调度可选下载。"""
        if self._pipeline is None:
            return []
        classified_hashes = await self._pipeline.ingest(items, auto_download=False)
        if auto_download and classified_hashes:
            await self.download(classified_hashes, task_name="clipboard_download")
        return classified_hashes

    async def reclassify(self, hashes: list[str]) -> dict:
        if self._pipeline is None:
            return {"status": "error", "reason": "pipeline unavailable"}

        if not self._spawn(self._pipeline.reclassify(hashes), name="reclassify"):
            return {"status": "error", "reason": "task manager unavailable"}
        return {"status": "started"}

    async def reclassify_filtered(self, item_filter: ItemFilter) -> dict:
        """按服务端筛选条件流式分批重分类（每批 500 条 Keyset 游标，绝不整库拉入内存）。"""
        if self._pipeline is None:
            return {"status": "error", "reason": "pipeline unavailable"}

        pipeline = self._pipeline

        async def _stream_reclassify() -> None:
            after_hash: str | None = None
            while True:
                _, batch, next_after = await self._store.query_filtered_hashes(
                    category=item_filter.category,
                    status_bucket=item_filter.status_bucket,
                    q=item_filter.q,
                    after_hash=after_hash,
                    limit=MAX_BATCH_RECLASSIFY,
                )
                if not batch:
                    break
                await pipeline.reclassify(batch)
                if next_after is None:
                    break
                after_hash = next_after

        if not self._spawn(_stream_reclassify(), name="reclassify_filtered"):
            return {"status": "error", "reason": "task manager unavailable"}
        return {"status": "started", "mode": "filter"}

    async def manually_reclassify(self, hash_prefix: str, category: str) -> dict:
        if len(hash_prefix) < 8:
            return {"status": "error", "reason": "hash 至少需要 8 位前缀"}

        matches = await self._store.get_hashes_by_prefix(hash_prefix)
        if not matches:
            return {"status": "not_found", "hash": hash_prefix}

        if len(matches) > 1:
            return {
                "status": "ambiguous",
                "matches": matches,
                "hash_prefix": hash_prefix,
                "hint": "请提供更长的 hash 前缀以精确定位",
            }

        match = matches[0]
        ok = await self._classification.manually_classified(match, category)
        if not ok:
            return {
                "status": "error",
                "reason": "条目不存在或当前状态不可编辑",
                "hash": match,
            }
        return {"status": "ok", "hash": match, "new_category": category}

    async def clear_items(self) -> dict:
        count = await self._discovery.cleared()
        return {"status": "cleared", "removed": count}

    async def remove_item(self, hash_key: str) -> bool:
        """删一条资源记录；返回 False 表示库里没有这个 hash。"""
        return await self._discovery.removed(hash_key)
