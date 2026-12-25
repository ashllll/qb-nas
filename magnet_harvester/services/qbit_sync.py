"""
QBitSyncLoop — background polling service for download-center (aria2 bridge) state sync.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
from dataclasses import dataclass
from typing import Protocol

from tenacity import AsyncRetrying, retry_if_exception_type, wait_exponential_jitter

from magnet_harvester.bus import MessageBus
from magnet_harvester.context.app_context import BackgroundTaskSpawner
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import DownloadTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager

log = logging.getLogger(__name__)

# 每轮取多少条做对账。分页 + 游标让 50k 活跃条目也不会每轮从头重扫，
# 单轮 60s 超时只跳过本页剩余，下一轮从断点继续。
_SYNC_PAGE_SIZE = 2000


class QBitSyncClient(Protocol):
    async def poll_torrent_snapshot(self) -> dict: ...
    async def poll_torrent_snapshot_with_removed(self) -> tuple[dict, set[str]]: ...
    def take_recently_removed(self) -> set[str]: ...


class _SyncRoundFailed(Exception):
    """内部信号：通知 tenacity 当前轮次同步失败并触发退避重试。"""


class _SyncWakeReset(Exception):
    """内部信号：热替换客户端或停止信号唤醒，跳出当前退避上下文。"""


@dataclass
class SyncBackoffPolicy:
    """Tracks qB sync retry delay after consecutive poll failures.

    使用数学上界钳制（并与 tenacity.wait_exponential_jitter 语义对齐），
    杜绝连续失败 1024+ 次时 2**failures 转 float 引发 OverflowError。
    """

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
        if self.failures >= max_exp:
            delay = cap
        else:
            delay = min(cap, math.ldexp(base, self.failures))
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
        qbit_client: QBitSyncClient,
        store: ItemStore,
        bus: MessageBus,
        poll_interval: float = 2.0,
        max_failure_backoff: float = 30.0,
        jitter: float = 0.0,
        task_manager: BackgroundTaskSpawner | None = None,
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
        self._downloads = downloads or DownloadTransitions(store=store, bus=bus)
        self._sync_cursor: str | None = None
        # qB 的「本轮删除」只在这一轮返回；分页时被删的尾部条目可能不在当前页，
        # 攒到它被翻到再消费，整轮走完（游标回 None）才清空。
        self._removed_pending: set[str] = set()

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

    async def replace_qbit_client(self, new_qbit: QBitSyncClient) -> None:
        """Align future sync polls with a newly committed qB adapter and reset cross-endpoint state."""
        async with self._lock:
            self._qbit = new_qbit
            self._sync_cursor = None
            self._removed_pending.clear()
            self._backoff.record_success()
            self._wake_event.set()

    async def _wait_interruptible(self, delay: float) -> bool:
        """等待 delay 秒；返回 True 表示被 stop 或 wake 事件提前打断。"""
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

    async def _tenacity_sleep(self, delay: float) -> None:
        interrupted = await self._wait_interruptible(delay)
        if interrupted:
            raise _SyncWakeReset()

    async def _run(self):
        while not self._stop_event.is_set():
            if self._wake_event.is_set():
                self._wake_event.clear()
            else:
                try:
                    interrupted = await self._wait_interruptible(self._backoff.base_delay)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("qB 同步等待异常，继续下一轮")
                    continue
                if self._stop_event.is_set():
                    break
                if interrupted and self._wake_event.is_set():
                    self._wake_event.clear()

            retrying = AsyncRetrying(
                wait=wait_exponential_jitter(
                    multiplier=max(0.001, self._backoff.base_delay * 2.0),
                    max=max(self._backoff.base_delay, self._backoff.max_delay),
                    exp_base=2,
                    jitter=self._backoff.jitter,
                ),
                retry=retry_if_exception_type(_SyncRoundFailed),
                sleep=self._tenacity_sleep,
                reraise=True,
            )
            try:
                async for attempt in retrying:
                    with attempt:
                        if self._stop_event.is_set():
                            break
                        if self._wake_event.is_set():
                            self._wake_event.clear()
                            raise _SyncWakeReset()

                        async with self._lock:
                            qbit = self._qbit
                        store = self._store
                        if qbit is None:
                            log.warning("下载中心同步跳过：下载器客户端为 None（可能尚未配置）")
                            break
                        if store is None:
                            log.error("下载中心同步跳过：store 为 None，数据持久化不可用")
                            break

                        # 一轮里的任何异常都只影响这一轮：由 tenacity 驱动退避重试，
                        # 绝不会因 2**failures 溢出或未捕获异常杀死后台同步循环。
                        try:
                            await self._sync_round(qbit, store)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self._backoff.record_failure()
                            log.exception("qB 状态同步轮次失败，按指数退避继续")
                            raise _SyncRoundFailed() from exc
                        else:
                            self._backoff.record_success()
            except _SyncWakeReset:
                if self._stop_event.is_set():
                    break
                self._wake_event.clear()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("qB 状态同步外层保护捕获意外异常，继续循环")

    async def _sync_round(self, qbit: QBitSyncClient, store: ItemStore) -> None:
        snapshot, removed_hashes = await qbit.poll_torrent_snapshot_with_removed()
        self._removed_pending.update(str(hash_key).lower() for hash_key in removed_hashes)
        tracked_items = await store.list_for_sync(
            after_hash=self._sync_cursor,
            limit=_SYNC_PAGE_SIZE,
        )
        if not tracked_items:
            self._sync_cursor = None
            self._removed_pending.clear()
            return

        progress = _ReconcileProgress()
        try:
            await asyncio.wait_for(
                self._reconcile_batch(tracked_items, snapshot, self._removed_pending, progress),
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
            # 页未满才算走完；页满/超时都从最后一条继续，避免尾部永远轮不到。
            page_exhausted = progress.processed >= len(tracked_items)
            self._sync_cursor = (
                progress.last_hash
                if progress.last_hash is not None
                and (not page_exhausted or len(tracked_items) >= _SYNC_PAGE_SIZE)
                else None
            )
            if self._sync_cursor is None:
                self._removed_pending.clear()

    async def _reconcile_batch(
        self,
        tracked_items: list,
        snapshot: dict,
        removed_hashes: set[str],
        progress: _ReconcileProgress | None = None,
    ):
        """逐条 reconcile tracked items，每次 reconcile 前后检查 stop 信号。"""
        for item in tracked_items:
            if self._stop_event.is_set():
                break

            hash_key = item.hash
            torrent = snapshot.get(hash_key.lower())
            is_removed = hash_key.lower() in removed_hashes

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
                log.error(
                    "reconcile_download_snapshot 失败 for %s: %s",
                    hash_key,
                    e,
                )
            if handled:
                removed_hashes.discard(hash_key.lower())

            if progress is not None:
                progress.processed += 1
                progress.last_hash = hash_key

            if self._stop_event.is_set():
                break
