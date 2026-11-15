"""Every submission uses fresh local classification, never stale stored routing."""

from __future__ import annotations

import asyncio

import pytest

from magnet_harvester.bus import Event, EventType, NullBus
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.store import AsyncItemStore, InMemoryItemStore
from tests.test_pipeline_phases import FakeClassifyPhase, FakeCrawlPhase, FakeDownloadPhase

HASH = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"


def make_item(**fields) -> MagnetItem:
    return MagnetItem(
        **{
            "hash": HASH,
            "name": "Synthetic nature documentary",
            "magnet": f"magnet:?xt=urn:btih:{HASH}",
            "category": "Manual old category",
            "save_path": "/synthetic/old",
            **fields,
        }
    )


@pytest.mark.asyncio
async def test_download_and_retry_replace_stored_category_and_save_path():
    store = AsyncItemStore(InMemoryItemStore())
    item = make_item()
    await store.add(item)
    classifier = FakeClassifyPhase(category="Documentaries")
    downloader = FakeDownloadPhase(success=False)
    pipeline = HarvestPipeline(FakeCrawlPhase(), classifier, downloader, store, NullBus())

    await pipeline.download([HASH])
    assert downloader.called_with == [
        (item.magnet[:20], "Documentaries", "/downloads/Documentaries")
    ]
    assert (await store.get(HASH)).status == TaskStatus.error

    classifier.category = "Nature"
    downloader.success = True
    await pipeline.download([HASH])

    assert downloader.called_with[-1] == (item.magnet[:20], "Nature", "/downloads/Nature")
    current = await store.get(HASH)
    assert (current.category, current.save_path, current.status) == (
        "Nature",
        "/downloads/Nature",
        TaskStatus.queued,
    )
    assert len(classifier.called_with) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raises", "no_callback", "missing", "empty", "blank", "late"])
async def test_classification_failure_never_submits_old_category(failure: str):
    class BrokenClassifier:
        async def classify_stream_batch(self, items: list[dict], on_result=None) -> None:
            if failure == "raises":
                raise RuntimeError("synthetic classification failure")
            if failure == "no_callback":
                return
            category = {"missing": None, "empty": "", "blank": "  ", "late": "Nature"}[failure]
            on_result(0, {"category": category, "save_path": "/synthetic/new"})
            if failure == "late":
                raise RuntimeError("synthetic failure after callback")

    store = AsyncItemStore(InMemoryItemStore())
    await store.add(make_item(status=TaskStatus.error))
    downloader = FakeDownloadPhase()
    pipeline = HarvestPipeline(FakeCrawlPhase(), BrokenClassifier(), downloader, store, NullBus())

    await pipeline.download([HASH])

    assert downloader.called_with == []
    current = await store.get(HASH)
    assert current.status == TaskStatus.pending
    assert "提交前分类失败" in current.error_msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.adding,
        TaskStatus.queued,
        TaskStatus.downloading,
        TaskStatus.paused,
        TaskStatus.success,
        TaskStatus.classifying,
        TaskStatus.skipped,
    ],
)
async def test_download_leaves_active_and_ineligible_records_unchanged(status: TaskStatus):
    store = AsyncItemStore(InMemoryItemStore())
    item = make_item(status=status, category=None, progress=42, torrent_state="synthetic:active")
    await store.add(item)
    classifier = FakeClassifyPhase()
    downloader = FakeDownloadPhase()
    pipeline = HarvestPipeline(FakeCrawlPhase(), classifier, downloader, store, NullBus())

    await pipeline.download([HASH, HASH])

    assert await store.get(HASH) == item
    assert classifier.called_with == []
    assert downloader.called_with == []


@pytest.mark.asyncio
async def test_concurrent_duplicate_requests_classify_and_submit_once():
    class YieldingClassifier(FakeClassifyPhase):
        async def classify_stream_batch(self, items: list[dict], on_result=None) -> None:
            await asyncio.sleep(0)
            await super().classify_stream_batch(items, on_result)

    store = AsyncItemStore(InMemoryItemStore())
    await store.add(make_item())
    classifier = YieldingClassifier(category="Nature")
    downloader = FakeDownloadPhase(success=False)
    pipeline = HarvestPipeline(FakeCrawlPhase(), classifier, downloader, store, NullBus())

    await asyncio.gather(pipeline.download([HASH, HASH]), pipeline.download([HASH]))

    assert len(classifier.called_with) == 1
    assert len(downloader.called_with) == 1


@pytest.mark.asyncio
async def test_reentrant_download_during_classified_event_does_not_submit_twice():
    class ReentrantBus(NullBus):
        async def emit(self, event: Event) -> None:
            if event.type == EventType.CLASSIFY_DONE:
                await pipeline.download([HASH])

    store = AsyncItemStore(InMemoryItemStore())
    await store.add(make_item())
    classifier = FakeClassifyPhase(category="Nature")
    downloader = FakeDownloadPhase(success=False)
    pipeline = HarvestPipeline(FakeCrawlPhase(), classifier, downloader, store, ReentrantBus())

    await pipeline.download([HASH])

    assert len(classifier.called_with) == 1
    assert len(downloader.called_with) == 1


@pytest.mark.asyncio
async def test_ingest_auto_download_reclassifies_at_submission():
    class ChangingClassifier(FakeClassifyPhase):
        async def classify_stream_batch(self, items: list[dict], on_result=None) -> None:
            self.category = "Preview" if not self.called_with else "Nature"
            await super().classify_stream_batch(items, on_result)

    store = AsyncItemStore(InMemoryItemStore())
    classifier = ChangingClassifier()
    downloader = FakeDownloadPhase()
    pipeline = HarvestPipeline(FakeCrawlPhase(), classifier, downloader, store, NullBus())
    item = make_item(category=None, save_path=None)

    assert await pipeline.ingest([item], auto_download=True) == [HASH]
    assert downloader.called_with == [(item.magnet[:20], "Nature", "/downloads/Nature")]
    assert (await store.get(HASH)).category == "Nature"


@pytest.mark.asyncio
async def test_submitting_does_not_overwrite_concurrent_active_state():
    class RacingStore(AsyncItemStore):
        async def get(self, hash_key: str) -> MagnetItem | None:
            item = await super().get(hash_key)
            if item is not None and item.status == TaskStatus.pending:
                await self.update(hash_key, status=TaskStatus.downloading, progress=42)
            return item

    store = RacingStore(InMemoryItemStore())
    await store.add(make_item())
    downloader = FakeDownloadPhase()
    pipeline = HarvestPipeline(FakeCrawlPhase(), FakeClassifyPhase(), downloader, store, NullBus())

    await pipeline.download([HASH])

    assert downloader.called_with == []
    current = await store.get(HASH)
    assert (current.status, current.progress) == (TaskStatus.downloading, 42)


@pytest.mark.asyncio
async def test_submission_failure_does_not_overwrite_synced_active_state():
    store = AsyncItemStore(InMemoryItemStore())
    await store.add(make_item())

    class SyncingDownloader(FakeDownloadPhase):
        async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool:
            await store.update(HASH, status=TaskStatus.paused, progress=42)
            raise RuntimeError("synthetic transport timeout")

    pipeline = HarvestPipeline(
        FakeCrawlPhase(), FakeClassifyPhase(), SyncingDownloader(), store, NullBus()
    )

    await pipeline.download([HASH])

    current = await store.get(HASH)
    assert (current.status, current.progress, current.error_msg) == (TaskStatus.paused, 42, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["classification_start", "classification", "submission"])
async def test_timeout_releases_only_owned_records_and_allows_retry(monkeypatch, phase: str):
    release = asyncio.Event()

    class BlockingClassifier(FakeClassifyPhase):
        async def classify_stream_batch(self, items: list[dict], on_result=None) -> None:
            if phase == "classification":
                await release.wait()
            await super().classify_stream_batch(items, on_result)

    class BlockingDownloader(FakeDownloadPhase):
        async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool:
            if phase == "submission":
                await release.wait()
            return await super().add_magnet(magnet, category, save_path)

    class BlockingBus(NullBus):
        async def emit(self, event: Event) -> None:
            if (
                phase == "classification_start"
                and event.type == EventType.STORE_CHANGED
                and event.data["item"]["status"] == TaskStatus.classifying
            ):
                await release.wait()

    store = AsyncItemStore(InMemoryItemStore())
    await store.add(make_item())
    active = make_item(hash="B" * 40, status=TaskStatus.adding, progress=42)
    await store.add(active)
    downloader = BlockingDownloader()
    pipeline = HarvestPipeline(
        FakeCrawlPhase(), BlockingClassifier(category="Nature"), downloader, store, BlockingBus()
    )
    wait_for = asyncio.wait_for

    async def short_timeout(awaitable, timeout):
        return await wait_for(awaitable, timeout=0.01)

    monkeypatch.setattr(asyncio, "wait_for", short_timeout)
    await pipeline.download([HASH, active.hash])

    current = await store.get(HASH)
    assert current.status == (TaskStatus.error if phase == "submission" else TaskStatus.pending)
    assert current.error_msg
    assert await store.get(active.hash) == active
    assert downloader.called_with == []

    release.set()
    await pipeline.download([HASH])
    assert len(downloader.called_with) == 1
    assert (await store.get(HASH)).status == TaskStatus.queued
