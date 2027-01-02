"""
Test QBitSyncLoop — background polling service for download-center state sync.
"""

import sys
import os
import asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from magnet_harvester.bus import EventType, MessageBus
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.store import FakeStore
from magnet_harvester.services.qbit_sync import QBitSyncLoop, SyncBackoffPolicy, _ReconcileProgress
from magnet_harvester.transitions import DownloadTransitions


class FakeQbitClient:
    def __init__(self):
        self._snapshot = {}
        self._removed = set()

    async def poll_torrent_snapshot(self):
        return dict(self._snapshot)

    async def poll_torrent_snapshot_with_removed(self):
        removed = set(self._removed)
        self._removed.clear()
        return dict(self._snapshot), removed

    def take_recently_removed(self):
        removed = set(self._removed)
        self._removed.clear()
        return removed

    def map_torrent_status(self, torrent):
        from magnet_harvester.models import TaskStatus

        state = str(torrent.get("state", ""))
        progress = float(torrent.get("progress") or 0.0)
        if state in {"error", "missingFiles"}:
            return {"status": TaskStatus.error, "progress": 0.0, "torrent_state": state}
        if progress >= 1.0:
            return {"status": TaskStatus.success, "progress": 100.0, "torrent_state": state}
        return {
            "status": TaskStatus.downloading,
            "progress": round(progress * 100, 1),
            "torrent_state": state,
        }


class SnapshotOnlyQbitClient:
    def __init__(self):
        self._snapshot = {}
        self._removed = set()

    async def poll_torrent_snapshot(self):
        return dict(self._snapshot)

    async def poll_torrent_snapshot_with_removed(self):
        removed = set(self._removed)
        self._removed.clear()
        return dict(self._snapshot), removed

    def take_recently_removed(self):
        removed = set(self._removed)
        self._removed.clear()
        return removed


class FailingQbitClient:
    def __init__(self):
        self.poll_calls = 0

    async def poll_torrent_snapshot(self):
        self.poll_calls += 1
        raise RuntimeError("qB offline")

    async def poll_torrent_snapshot_with_removed(self):
        self.poll_calls += 1
        raise RuntimeError("qB offline")

    def take_recently_removed(self):
        return set()


class RecordingStore(FakeStore):
    def __init__(self):
        super().__init__()
        self.list_calls = 0

    async def list_for_sync(self, *args, **kwargs):
        self.list_calls += 1
        return await super().list_for_sync(*args, **kwargs)


class FakeTaskManager:
    def __init__(self):
        self.calls = []

    def create(self, coro, name=None):
        self.calls.append(name)
        return asyncio.create_task(coro, name=name)


def test_sync_backoff_policy_increases_after_failures_and_resets_on_success():
    policy = SyncBackoffPolicy(base_delay=2.0, max_delay=10.0)

    assert policy.next_delay() == 2.0

    policy.record_failure()
    assert policy.next_delay() == 4.0

    policy.record_failure()
    assert policy.next_delay() == 8.0

    policy.record_failure()
    assert policy.next_delay() == 10.0

    policy.record_success()
    assert policy.next_delay() == 2.0


@pytest.mark.asyncio
async def test_lifecycle_start_stop():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)

    await loop.start()
    assert loop._task is not None
    assert not loop._task.done()

    await loop.stop()
    assert loop._task.done()


@pytest.mark.asyncio
async def test_start_uses_injected_task_manager():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()
    tasks = FakeTaskManager()

    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.05,
        task_manager=tasks,
    )

    await loop.start()
    assert loop._task is not None
    assert tasks.calls == ["qbit-sync-loop"]

    await loop.stop()


@pytest.mark.asyncio
async def test_sync_updates_tracked_item_status():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()

    # Seed a tracked item
    item = MagnetItem(
        hash="AAAA",
        name="Test",
        magnet="magnet:?xt=urn:btih:AAAA",
        status=TaskStatus.queued,
    )
    await store.add(item)

    # qB reports it as downloading
    qbit._snapshot = {"aaaa": {"state": "downloading", "progress": 0.42}}

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)
    await loop.start()
    await asyncio.sleep(0.15)  # Let one poll cycle run
    await loop.stop()

    updated = await store.get("AAAA")
    assert updated.status == TaskStatus.downloading
    assert updated.progress == 42.0


@pytest.mark.asyncio
async def test_sync_maps_qbit_snapshot_without_adapter_mapper():
    qbit = SnapshotOnlyQbitClient()
    store = FakeStore()
    bus = MessageBus()

    item = MagnetItem(
        hash="CCCC",
        name="Test",
        magnet="magnet:?xt=urn:btih:CCCC",
        status=TaskStatus.queued,
    )
    await store.add(item)
    qbit._snapshot = {"cccc": {"state": "stalledDL", "progress": 0.875}}

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)
    await loop.start()
    await asyncio.sleep(0.15)
    await loop.stop()

    updated = await store.get("CCCC")
    assert updated.status == TaskStatus.downloading
    assert updated.progress == 87.5
    assert updated.torrent_state == "stalledDL"


@pytest.mark.asyncio
async def test_sync_detects_removed_torrent():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()

    item = MagnetItem(
        hash="BBBB",
        name="Test",
        magnet="magnet:?xt=urn:btih:BBBB",
        status=TaskStatus.downloading,
    )
    await store.add(item)

    qbit._removed = {"bbbb"}

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)
    await loop.start()
    await asyncio.sleep(0.15)
    await loop.stop()

    updated = await store.get("BBBB")
    assert updated.status == TaskStatus.error
    assert updated.torrent_state == "removed"


@pytest.mark.asyncio
async def test_no_tracked_items_skips_poll():
    class CountingQbitClient(FakeQbitClient):
        def __init__(self):
            super().__init__()
            self.poll_calls = 0

        async def poll_torrent_snapshot_with_removed(self):
            self.poll_calls += 1
            return await super().poll_torrent_snapshot_with_removed()

    qbit = CountingQbitClient()
    store = FakeStore()
    bus = MessageBus()

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.03)
    await loop.start()
    await asyncio.sleep(0.12)
    assert qbit.poll_calls == 0, "空队列时必须跳过 poll_torrent_snapshot_with_removed"
    assert not loop._task.done(), "空队列休眠期间同步循环必须保持存活"

    # 新任务入队后通过 wake() 立即唤醒拉取
    await store.add(
        MagnetItem(
            hash="WAKE1",
            name="WakeTask",
            magnet="magnet:?xt=urn:btih:WAKE1",
            status=TaskStatus.queued,
        )
    )
    qbit._snapshot = {"wake1": {"state": "downloading", "progress": 0.5}}
    loop.wake()
    for _ in range(50):
        if qbit.poll_calls >= 1 and (await store.get("WAKE1")).status == TaskStatus.downloading:
            break
        await asyncio.sleep(0.01)
    assert qbit.poll_calls >= 1
    assert (await store.get("WAKE1")).status == TaskStatus.downloading

    # 非空 -> 空切换时清理旧活跃哈希缓存并再次停止轮询
    qbit._snapshot = {"wake1": {"state": "uploading", "progress": 1.0}}
    loop.wake()
    for _ in range(50):
        if (await store.get("WAKE1")).status == TaskStatus.success:
            break
        await asyncio.sleep(0.01)
    assert (await store.get("WAKE1")).status == TaskStatus.success

    calls_before_idle = qbit.poll_calls
    loop.wake()
    await asyncio.sleep(0.10)
    assert qbit.poll_calls == calls_before_idle, "任务全部终态变为空队列后应恢复零轮询"
    assert loop._last_active_hashes == set()
    assert loop._removed_pending == set()
    await loop.stop()


@pytest.mark.asyncio
async def test_sync_failure_backs_off_without_scanning_store():
    qbit = FailingQbitClient()
    store = RecordingStore()
    bus = MessageBus()
    await store.add(
        MagnetItem(
            hash="WAITING",
            name="Waiting",
            magnet="magnet:?xt=urn:btih:WAITING",
            status=TaskStatus.queued,
        )
    )

    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.01,
        max_failure_backoff=0.05,
    )

    await loop.start()
    await asyncio.sleep(0.035)
    await loop.stop()

    assert qbit.poll_calls >= 1
    assert loop._backoff.failures >= 1
    assert store.list_calls == qbit.poll_calls


class FakeTransitions:
    """Records reconcile_snapshot calls for delegation assertions."""

    def __init__(self):
        self.calls = []

    async def reconcile_snapshot(
        self,
        hash_key: str,
        item: MagnetItem,
        torrent: dict | None,
        *,
        was_removed: bool = False,
    ) -> bool:
        self.calls.append(
            {
                "hash_key": hash_key,
                "item": item,
                "torrent": torrent,
                "was_removed": was_removed,
            }
        )
        return True


class SlowAfterFirstTransitions:
    def __init__(self):
        self.calls = 0

    async def reconcile_snapshot(
        self,
        hash_key: str,
        item: MagnetItem,
        torrent: dict | None,
        *,
        was_removed: bool = False,
    ) -> bool:
        self.calls += 1
        if self.calls > 1:
            await asyncio.sleep(10)
        return True


class RecordingBus(MessageBus):
    """Records every emitted event for event-order assertions."""

    def __init__(self):
        super().__init__()
        self.events = []

    async def emit(self, event):
        self.events.append(event)


@pytest.mark.asyncio
async def test_sync_delegates_reconciliation_to_transitions():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()
    transitions = FakeTransitions()

    present_item = MagnetItem(
        hash="PRESENT",
        name="Present",
        magnet="magnet:?xt=urn:btih:PRESENT",
        status=TaskStatus.queued,
    )
    removed_item = MagnetItem(
        hash="REMOVED",
        name="Removed",
        magnet="magnet:?xt=urn:btih:REMOVED",
        status=TaskStatus.downloading,
    )
    await store.add(present_item)
    await store.add(removed_item)

    qbit._snapshot = {"present": {"state": "downloading", "progress": 0.42}}
    qbit._removed = {"removed"}

    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.05,
        downloads=transitions,
    )
    await loop.start()
    await asyncio.sleep(0.15)
    await loop.stop()

    calls_by_hash = {c["hash_key"]: c for c in transitions.calls}
    assert set(calls_by_hash) == {"PRESENT", "REMOVED"}

    present_calls = [c for c in transitions.calls if c["hash_key"] == "PRESENT"]
    assert any(
        c["item"] == present_item
        and c["torrent"] == {"state": "downloading", "progress": 0.42}
        and c["was_removed"] is False
        for c in present_calls
    )

    removed_calls = [c for c in transitions.calls if c["hash_key"] == "REMOVED"]
    assert any(
        c["item"] == removed_item and c["torrent"] is None and c["was_removed"] is True
        for c in removed_calls
    )


@pytest.mark.asyncio
async def test_reconcile_progress_excludes_cancelled_inflight_item():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()
    transitions = SlowAfterFirstTransitions()

    items = [
        MagnetItem(
            hash="DONE",
            name="Done",
            magnet="magnet:?xt=urn:btih:DONE",
            status=TaskStatus.queued,
        ),
        MagnetItem(
            hash="SLOW",
            name="Slow",
            magnet="magnet:?xt=urn:btih:SLOW",
            status=TaskStatus.queued,
        ),
    ]
    progress = _ReconcileProgress()
    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.05,
        downloads=transitions,
    )

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            loop._reconcile_batch(items, {}, set(), progress),
            timeout=0.01,
        )

    assert transitions.calls == 2
    assert progress.processed == 1


@pytest.mark.asyncio
async def test_sync_routine_queued_to_downloading_does_not_emit_download_result():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = RecordingBus()
    transitions = DownloadTransitions(store=store, bus=bus)

    item = MagnetItem(
        hash="OSC",
        name="Oscillating",
        magnet="magnet:?xt=urn:btih:OSC",
        status=TaskStatus.queued,
    )
    await store.add(item)

    qbit._snapshot = {"osc": {"state": "downloading", "progress": 0.42}}

    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.05,
        downloads=transitions,
    )
    await loop.start()
    await asyncio.sleep(0.15)
    await loop.stop()

    updated = await store.get("OSC")
    assert updated.status == TaskStatus.downloading
    assert updated.progress == 42.0
    assert any(e.type == EventType.STORE_CHANGED for e in bus.events)
    assert not any(e.type == EventType.DOWNLOAD_RESULT for e in bus.events)


@pytest.mark.asyncio
async def test_sync_removed_torrent_emits_store_changed_and_download_result():
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = RecordingBus()
    transitions = DownloadTransitions(store=store, bus=bus)

    item = MagnetItem(
        hash="GONE",
        name="Gone",
        magnet="magnet:?xt=urn:btih:GONE",
        status=TaskStatus.downloading,
    )
    await store.add(item)

    qbit._removed = {"gone"}

    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        poll_interval=0.05,
        downloads=transitions,
    )
    await loop.start()
    await asyncio.sleep(0.15)
    await loop.stop()

    updated = await store.get("GONE")
    assert updated.status == TaskStatus.error
    assert updated.torrent_state == "removed"
    assert any(e.type == EventType.STORE_CHANGED for e in bus.events)
    assert any(e.type == EventType.DOWNLOAD_RESULT for e in bus.events)


@pytest.mark.asyncio
async def test_concurrent_start_creates_only_one_task():
    """并发调用 start() 只应创建一个同步任务，不应出现双重任务。"""
    qbit = FakeQbitClient()
    store = FakeStore()
    bus = MessageBus()

    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)

    # 并发发起多个 start()
    await asyncio.gather(loop.start(), loop.start(), loop.start())

    # 应只有一个 task
    assert loop._task is not None
    assert not loop._task.done()

    # 再次 start() 不应创建新 task
    first_task = loop._task
    await loop.start()
    assert loop._task is first_task, "重复 start() 不应替换已有 task"

    await loop.stop()


class FlakyListStore(FakeStore):
    """第一次同步取页抛 SQLite 错误（locked/IO），之后正常。"""

    def __init__(self):
        super().__init__()
        self.list_calls = 0

    def list_for_sync(self, *args, **kwargs):
        self.list_calls += 1
        if self.list_calls == 1:
            import sqlite3

            raise sqlite3.OperationalError("database is locked")
        return super().list_for_sync(*args, **kwargs)


@pytest.mark.asyncio
async def test_sync_loop_survives_store_error_and_keeps_polling():
    """一轮取库失败不能让同步循环永久停摆（循环死了不会自己重启）。"""
    store = FlakyListStore()
    hash_key = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"
    await store.add(
        MagnetItem(
            hash=hash_key,
            name="x",
            magnet=f"magnet:?xt=urn:btih:{hash_key}",
            status=TaskStatus.downloading,
        )
    )

    qbit = FakeQbitClient()
    qbit._snapshot = {hash_key.lower(): {"state": "uploading", "progress": 1.0}}
    loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=MessageBus(),
        poll_interval=0.01,
    )

    await loop.start()
    try:
        for _ in range(100):
            if (await store.get(hash_key)).status == TaskStatus.success:
                break
            await asyncio.sleep(0.01)
        assert loop._task is not None and not loop._task.done(), "同步循环不能因为一轮异常就退出"
        assert (await store.get(hash_key)).status == TaskStatus.success, "下一轮应继续对账"
    finally:
        await loop.stop()


@pytest.mark.asyncio
async def test_empty_to_full_page_passes_none_active_hashes_not_empty_set(monkeypatch):
    """P1-3 回归：空队列后满页或分页续扫必须传 active_hashes=None，绝不遗留空 set() 导致漏对账。"""
    import magnet_harvester.services.qbit_sync as qbit_sync_mod

    monkeypatch.setattr(qbit_sync_mod, "_SYNC_PAGE_SIZE", 2)

    class ActiveHashesRecordingQbit(FakeQbitClient):
        def __init__(self):
            super().__init__()
            self.seen_active_hashes = []

        async def poll_torrent_snapshot_with_removed(self, *, active_hashes=None):
            self.seen_active_hashes.append(active_hashes)
            return await super().poll_torrent_snapshot_with_removed()

    qbit = ActiveHashesRecordingQbit()
    store = FakeStore()
    bus = MessageBus()
    loop = QBitSyncLoop(qbit_client=qbit, store=store, bus=bus, poll_interval=0.05)

    # 先跑一轮空队列，令 _last_active_hashes 变为 set()
    await loop._sync_round(qbit, store)
    assert qbit.seen_active_hashes == []
    assert loop._last_active_hashes == set()

    # 一次性入队 >= _SYNC_PAGE_SIZE (2 条)
    for h in ("H001", "H002", "H003"):
        await store.add(
            MagnetItem(
                hash=h,
                name=h,
                magnet=f"magnet:?xt=urn:btih:{h}",
                status=TaskStatus.queued,
            )
        )
    qbit._snapshot = {
        "h001": {"state": "downloading", "progress": 0.2},
        "h002": {"state": "downloading", "progress": 0.4},
        "h003": {"state": "downloading", "progress": 0.6},
    }

    # 第一页满页（len == _SYNC_PAGE_SIZE）必须传 None
    await loop._sync_round(qbit, store)
    assert qbit.seen_active_hashes[-1] is None, "满页切换不得传空 set()"
    assert loop._last_active_hashes is None

    # 第二页续扫（cursor_before is not None）也必须传 None
    await loop._sync_round(qbit, store)
    assert qbit.seen_active_hashes[-1] is None, "分页续扫不得传空 set()"


@pytest.mark.asyncio
async def test_pipeline_download_submission_wakes_sync_loop():
    """P2-3 回归：HarvestPipeline 提交下载成功后应立即调用 qbit_sync.wake() 唤醒同步循环。"""
    from magnet_harvester.pipeline import HarvestPipeline

    class DummyQbit:
        last_error = ""

        async def add_magnet(self, magnet, category, save_path=""):
            return True

    class DummyCrawler:
        pass

    class DummyClassifier:
        pass

    class RecordingSync:
        def __init__(self):
            self.wake_calls = 0

        def wake(self):
            self.wake_calls += 1

    store = FakeStore()
    bus = MessageBus()
    h = "WAKEPIPE0123456789ABCDEF0123456789ABCDEF"
    await store.add(
        MagnetItem(
            hash=h,
            name="WakePipe",
            magnet=f"magnet:?xt=urn:btih:{h}",
            status=TaskStatus.pending,
            category="Movie",
            category_locked=True,
        )
    )
    sync = RecordingSync()
    pipeline = HarvestPipeline(
        crawler=DummyCrawler(),
        classifier=DummyClassifier(),
        qbit=DummyQbit(),
        store=store,
        bus=bus,
        qbit_sync=sync,
    )
    await pipeline.download([h])
    assert sync.wake_calls == 1
    assert (await store.get(h)).status == TaskStatus.queued
