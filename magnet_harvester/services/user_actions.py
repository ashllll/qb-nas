"""Shared user action execution for HTTP routes and agent tools."""

from __future__ import annotations

import logging

from magnet_harvester.context.app_context import BackgroundTaskSpawner, StatsTracker
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.pipeline import PipelineProtocol
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import ClassificationTransitions, DiscoveryTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.infohash import normalize_infohash

log = logging.getLogger(__name__)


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

        # 预检：与 DownloadTransitions.submitting 的前置条件一致（pending/error → adding），
        # 避免「已提交 N 个」与实际受理数不符、被跳过的条目毫无反馈
        hashes = list(dict.fromkeys(normalize_infohash(h) or h for h in hashes))
        eligible: list[str] = []
        skipped = 0
        stored = await self._store.get_many(hashes)
        for h in hashes:
            item = stored.get(h)
            if item is not None and item.status in {TaskStatus.pending, TaskStatus.error}:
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

        if not self._spawn(self._pipeline.download(eligible), name=task_name):
            return {"status": "error", "reason": "task manager unavailable"}
        if self._stats is not None:
            self._stats.record_download()
        return {"status": "started", "count": len(eligible), "skipped": skipped}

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
