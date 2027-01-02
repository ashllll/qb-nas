"""
QBitSyncLoop — background polling service for download-center (aria2 bridge) state sync.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import random
from dataclasses import dataclass
from typing import TYPE_CHECKING

from magnet_harvester.bus import MessageBus
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import DownloadTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager

if TYPE_CHECKING:
    from magnet_harvester.aria2_client import Aria2BridgeClient

log = logging.getLogger(__name__)

_SYNC_PAGE_SIZE = 2000


@dataclass
class SyncBackoffPolicy:
    """指数退避 + 抖动策略（使用 math.ldexp 数学钳制，杜绝连续失败 1024+ 次溢出）。"""

    base_delay: float
    max_delay: float
    failures: int = 0
    jitter: float = 0.0

    def next_delay(self) -> float:
        base = max(0.0, float(self.base_delay))
        cap = max(base, float(self.max_delay))
        if self.failures <= 0:
            return base
        if base <= 0.0:
            return 0.0
        if base >= cap:
            return cap
        max_exp = math.ceil(math.log2(cap / base))
        delay = cap if self.failures >= max_exp else min(cap, math.ldexp(base, self.failures))
        if self.jitter > 0.0:
            delay = min(cap, delay + random.uniform(0.0, self.jitter))
        return delay

    def record_success(self) -> None:
        self.failures = 0

    def record_failure(self) -> None:
        self.failures += 1


@dataclass
class _ReconcileProgress:
    processed: int = 0
    last_hash: str | None = None


class QBitSyncLoop:
    """Polls the download center state and reconciles tracked items."""

    def __init__(
        self,
        qbit_client: Aria2BridgeClient,
        store: ItemStore,
        bus: MessageBus,
        poll_interval: float = 2.0,
        max_failure_backoff: float = 30.0,
        jitter: float = 0.0,
        task_manager: BGTaskManager | None = None,
        downloads: DownloadTransitions | None = None,
    ):
        self._qbit = qbit_client
        self._store = store
        self._bus = bus
        self._backoff = SyncBackoffPolicy(
            base_delay=poll_interval,
            max_delay=max_failure_backoff,
            jitter=jitter,
        )
        self._task_manager = task_manager
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._client_gen: int = 0
        self._downloads = downloads or DownloadTransitions(store=store, bus=bus)
        self._sync_cursor: str | None = None
        self._removed_pending: set[str] = set()
        self._last_active_hashes: set[str] | None = None

    async def start(self):
        async with self._lock:
            if self._task is not None and not self._task.done():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._task = BGTaskManager.spawn(
                self._run(),
                task_manager=self._task_manager,
                name="qbit-sync-loop",
            )

    async def stop(self):
        self._stop_event.set()
        self._wake_event.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass

    def _is_stale_client(self, qbit: Aria2BridgeClient, gen: int) -> bool:
        return self._client_gen != gen or self._qbit is not qbit

    async def replace_qbit_client(self, new_qbit: Aria2BridgeClient) -> None:
        """热替换客户端后递增代际号、重置跨端点游标与退避计数并立刻唤醒下一轮。"""
        async with self._lock:
            self._client_gen += 1
            self._qbit = new_qbit
            self._sync_cursor = None
            self._removed_pending = set()
            self._last_active_hashes = None
            self._backoff.record_success()
            self._wake_event.set()

    async def _wait_interruptible(self, delay: float) -> bool:
        if self._stop_event.is_set() or self._wake_event.is_set():
            return True
        stop_wait = asyncio.create_task(self._stop_event.wait())
        wake_wait = asyncio.create_task(self._wake_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_wait, wake_wait},
                timeout=max(0.0, delay),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return bool(done)
        except BaseException:
            for task in (stop_wait, wake_wait):
                task.cancel()
            await asyncio.gather(stop_wait, wake_wait, return_exceptions=True)
            raise

    async def _run(self):
        while not self._stop_event.is_set():
            if self._wake_event.is_set():
                self._wake_event.clear()
            else:
                try:
                    interrupted = await self._wait_interruptible(self._backoff.next_delay())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("qB 同步等待异常，继续下一轮")
                    continue
                if self._stop_event.is_set():
                    break
                if interrupted and self._wake_event.is_set():
                    self._wake_event.clear()

            async with self._lock:
                qbit = self._qbit
                gen = self._client_gen
            store = self._store
            if qbit is None:
                log.warning("下载中心同步跳过：下载器客户端为 None（可能尚未配置）")
                continue
            if store is None:
                log.error("下载中心同步跳过：store 为 None，数据持久化不可用")
                continue

            try:
                await self._sync_round(qbit, store, gen)
            except asyncio.CancelledError:
                raise
            except Exception:
                if not self._is_stale_client(qbit, gen):
                    self._backoff.record_failure()
                log.exception("qB 状态同步轮次失败，按指数退避继续")
            else:
                if not self._is_stale_client(qbit, gen):
                    self._backoff.record_success()

    def wake(self) -> None:
        """新任务入队或状态变更时立刻唤醒休眠中的同步循环。"""
        self._wake_event.set()

    async def _sync_round(
        self, qbit: Aria2BridgeClient, store: ItemStore, gen: int | None = None
    ) -> None:
        round_gen = self._client_gen if gen is None else gen
        cursor_before = self._sync_cursor
        tracked_items = await store.list_for_sync(
            after_hash=cursor_before,
            limit=_SYNC_PAGE_SIZE,
        )
        if self._is_stale_client(qbit, round_gen):
            return

        if not tracked_items:
            if cursor_before is not None:
                self._sync_cursor = None
                self._removed_pending.clear()
                tracked_items = await store.list_for_sync(
                    after_hash=None,
                    limit=_SYNC_PAGE_SIZE,
                )
                if self._is_stale_client(qbit, round_gen):
                    return
                cursor_before = None
            if not tracked_items:
                self._sync_cursor = None
                self._removed_pending.clear()
                self._last_active_hashes = set()
                return

        if cursor_before is None and len(tracked_items) < _SYNC_PAGE_SIZE:
            active_hashes = {item.hash.lower() for item in tracked_items}
            self._last_active_hashes = active_hashes
        else:
            active_hashes = None
            self._last_active_hashes = None

        poll_fn = qbit.poll_torrent_snapshot_with_removed
        try:
            accepts_filter = "active_hashes" in inspect.signature(poll_fn).parameters
        except (TypeError, ValueError):
            accepts_filter = False
        if accepts_filter:
            snapshot, removed_hashes = await poll_fn(active_hashes=active_hashes)
        else:
            snapshot, removed_hashes = await poll_fn()
        if self._is_stale_client(qbit, round_gen):
            return

        removed_pending = self._removed_pending
        removed_pending.update(str(hash_key).lower() for hash_key in removed_hashes)

        progress = _ReconcileProgress()
        try:
            await asyncio.wait_for(
                self._reconcile_batch(
                    tracked_items,
                    snapshot,
                    removed_pending,
                    progress,
                    qbit=qbit,
                    gen=round_gen,
                ),
                timeout=60.0,
            )
        except asyncio.TimeoutError:
            remaining = max(len(tracked_items) - progress.processed, 0)
            log.warning(
                "同步轮次超时（60s），已处理 %d 条，跳过剩余 %d 条",
                progress.processed,
                remaining,
            )
        finally:
            if not self._is_stale_client(qbit, round_gen):
                page_exhausted = progress.processed >= len(tracked_items)
                self._sync_cursor = (
                    progress.last_hash
                    if progress.last_hash is not None
                    and (not page_exhausted or len(tracked_items) >= _SYNC_PAGE_SIZE)
                    else None
                )
                if self._sync_cursor is None:
                    removed_pending.clear()

    async def _reconcile_batch(
        self,
        tracked_items: list,
        snapshot: dict,
        removed_hashes: set[str],
        progress: _ReconcileProgress | None = None,
        *,
        qbit: Aria2BridgeClient | None = None,
        gen: int | None = None,
    ):
        """批量对账 tracked items，每次写前后检查 stop 与客户端代际号防止旧端点串写。"""
        for item in tracked_items:
            if self._stop_event.is_set():
                break
            if qbit is not None and gen is not None and self._is_stale_client(qbit, gen):
                break

            hash_key = item.hash
            lower_h = hash_key.lower()
            torrent = snapshot.get(lower_h)
            is_removed = lower_h in removed_hashes

            handled = False
            try:
                await self._downloads.reconcile_snapshot(
                    hash_key,
                    item,
                    torrent,
                    was_removed=is_removed,
                )
                handled = True
            except Exception as e:
                log.error("reconcile_download_snapshot 失败 for %s: %s", hash_key, e)

            if qbit is not None and gen is not None and self._is_stale_client(qbit, gen):
                break
            if handled and is_removed:
                removed_hashes.discard(lower_h)

            if progress is not None:
                progress.processed += 1
                progress.last_hash = hash_key

            if self._stop_event.is_set():
                break
