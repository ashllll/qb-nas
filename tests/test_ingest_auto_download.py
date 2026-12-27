"""Mac 采集通过真实装配、分类和下载管道自动提交；网页保持只入库。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from magnet_harvester.assembly import _build_services
from magnet_harvester.bus import MessageBus
from magnet_harvester.classifier.local_classifier import LocalClassifier
from magnet_harvester.errors import ErrorHandler
from magnet_harvester.jobs import JobStore
from magnet_harvester.models import IngestKind, IngestRequest, MagnetItem, TaskStatus
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.services.stats import SystemStats
from magnet_harvester.store import InMemoryItemStore
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.utils.bg_tasks import BGTaskManager
from tests.test_ingest_service import (
    HEX,
    MAGNET,
    MAGNET_1080P,
    ROOT_URL,
    RecordingCrawler,
    RecordingDownloader,
    found_event,
)


class RecordingTaskManager(BGTaskManager):
    def __init__(self):
        super().__init__()
        self.tasks: list[asyncio.Task] = []

    def create(self, coro, name=None):
        task = super().create(coro, name=name)
        self.tasks.append(task)
        return task

    async def drain(self):
        await asyncio.gather(*self.tasks)


def build_auto(tmp_path, *, crawler=None, classifier=None, downloader=None, store=None, bus=None):
    store = store or InMemoryItemStore()
    bus = bus or MessageBus()
    crawler = crawler or RecordingCrawler([])
    classifier = classifier or LocalClassifier()
    downloader = downloader or RecordingDownloader()
    manager = RecordingTaskManager()
    jobs = JobStore(tmp_path / "auto-jobs.db")
    discovery = DiscoveryTransitions(store, bus)
    classification = ClassificationTransitions(store, bus)
    downloads = DownloadTransitions(store, bus)
    pipeline = HarvestPipeline(
        crawler, classifier, downloader, store, bus, manager, discovery, classification, downloads
    )
    _, _, _, service, broadcaster = _build_services(
        store,
        bus,
        pipeline,
        downloader,
        classifier,
        manager,
        discovery,
        classification,
        downloads,
        SystemStats(),
        ErrorHandler(),
        crawler,
        jobs,
    )
    broadcaster.shutdown()
    return service, store, jobs, downloader, manager


@pytest.mark.asyncio
async def test_mac_magnet_is_submitted_through_assembled_pipeline(tmp_path):
    service, store, _jobs, downloader, manager = build_auto(tmp_path)
    try:
        result = await service.handle_event(
            IngestRequest(event_id="mac-1", kind=IngestKind.magnet, value=MAGNET)
        )
        assert result["status"] == "accepted"
        item = await store.get(HEX)
        assert item.status == TaskStatus.queued
        assert downloader.calls == [(item.magnet, item.category, item.save_path)]
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_mac_non_4k_magnet_is_not_submitted(tmp_path):
    service, store, _jobs, downloader, manager = build_auto(tmp_path)
    try:
        result = await service.handle_event(
            IngestRequest(
                event_id="mac-1080p",
                kind=IngestKind.magnet,
                value=MAGNET_1080P,
            )
        )

        assert result["status"] == "rejected"
        assert await store.count() == 0
        assert downloader.calls == []
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_mac_url_submits_each_discovery_before_crawl_finishes(tmp_path):
    downloader = RecordingDownloader()

    class StreamingCrawler(RecordingCrawler):
        async def crawl(self, url, depth=1):
            yield found_event(HEX, "Movie.2024.2160p")
            assert len(downloader.calls) == 1
            yield found_event("A" * 40, "Second.2160p")
            assert len(downloader.calls) == 2
            yield {"type": "done", "total": 2, "url": url}

    service, store, jobs, _, manager = build_auto(
        tmp_path, crawler=StreamingCrawler([]), downloader=downloader
    )
    try:
        result = await service.ingest_url(ROOT_URL, source="mac", auto_start=False)
        assert service.start_job(result["job_id"])
        await manager.drain()
        job = await jobs.get(result["job_id"])
        assert job.status == "done"
        assert job.added == 2
        assert (await store.get(HEX)).status == TaskStatus.queued
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raise", "empty", "missing_category"])
async def test_initial_classification_failure_never_submits_or_finishes_job(tmp_path, failure):
    class FailingOnceClassifier(LocalClassifier):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def classify_one(self, name):
            self.calls += 1
            if self.calls == 1:
                if failure == "raise":
                    raise ValueError("分类暂不可用")
                return {} if failure == "empty" else {"save_path": "/wrong"}
            return super().classify_one(name)

    service, store, jobs, downloader, manager = build_auto(
        tmp_path,
        crawler=RecordingCrawler([found_event(HEX, "Movie.2160p")]),
        classifier=FailingOnceClassifier(),
    )
    try:
        result = await service.ingest_url(ROOT_URL, source="mac")
        await manager.drain()
        assert (await jobs.get(result["job_id"])).status == "error"
        item = await store.get(HEX)
        assert item.status == TaskStatus.pending
        assert item.error_msg
        assert downloader.calls == []
        assert (await service.retry_job(result["job_id"]))["ok"]
        await manager.drain()
        assert (await jobs.get(result["job_id"])).status == "done"
        assert (await store.get(HEX)).status == TaskStatus.queued
        assert len(downloader.calls) == 1
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["mac", "ui"])
@pytest.mark.parametrize("status", ["queued", "running"])
async def test_resumed_job_uses_persisted_source_for_existing_pending_item(
    tmp_path, source, status
):
    crawler = RecordingCrawler([found_event(HEX, "Movie.2160p")])
    service, store, jobs, downloader, manager = build_auto(tmp_path, crawler=crawler)
    await service.ingest_magnet_text(MAGNET, source="ui")
    result = await service.ingest_url(ROOT_URL, source=source, auto_start=False)
    await jobs.update(result["job_id"], status=status)
    await service.shutdown()
    await manager.shutdown()

    restarted, _, reopened, _, new_manager = build_auto(
        tmp_path, crawler=crawler, store=store, downloader=downloader
    )
    try:
        assert await restarted.resume_pending() == 1
        await new_manager.drain()
        assert (await reopened.get(result["job_id"])).source == source
        assert (await reopened.get(result["job_id"])).status == "done"
        expected = TaskStatus.queued if source == "mac" else TaskStatus.pending
        assert (await store.get(HEX)).status == expected
        assert len(downloader.calls) == (1 if source == "mac" else 0)
    finally:
        await restarted.shutdown()
        await new_manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.adding,
        TaskStatus.queued,
        TaskStatus.downloading,
        TaskStatus.paused,
        TaskStatus.success,
    ],
)
async def test_mac_duplicate_preserves_active_or_successful_download(tmp_path, status):
    crawler = RecordingCrawler([found_event(HEX, "Changed.Name")])
    service, store, jobs, downloader, manager = build_auto(tmp_path, crawler=crawler)
    original = MagnetItem(hash=HEX, magnet=MAGNET, name="Original", status=status)
    await store.add(original)
    try:
        result = await service.handle_event(
            IngestRequest(event_id="active-mac", kind=IngestKind.magnet, value=MAGNET)
        )
        assert result["status"] == "duplicate"
        job = await service.ingest_url(ROOT_URL, source="mac")
        await manager.drain()
        assert (await jobs.get(job["job_id"])).status == "done"
        assert (await store.get(HEX)).model_dump() == original.model_dump()
        assert downloader.calls == []
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_failed_mac_submission_can_retry_same_event_without_duplicate_download(tmp_path):
    downloader = RecordingDownloader(success=False)
    service, store, jobs, _, manager = build_auto(tmp_path, downloader=downloader)
    request = IngestRequest(event_id="retry-mac", kind=IngestKind.magnet, value=MAGNET)
    try:
        with pytest.raises(RuntimeError, match="桥接不可用"):
            await service.handle_event(request)
        assert await jobs.get_event(request.event_id) is None
        assert (await store.get(HEX)).status == TaskStatus.error
        downloader.success = True
        assert (await service.handle_event(request))["ok"]
        assert (await store.get(HEX)).status == TaskStatus.queued
        assert (await service.handle_event(request))["status"] == "duplicate"
        assert len(downloader.calls) == 2
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_web_pending_item_new_mac_event_submits_once_under_concurrency(tmp_path):
    service, store, _jobs, downloader, manager = build_auto(tmp_path)
    try:
        web = await service.ingest_magnet_text(MAGNET, source="ui")
        assert web["status"] == "accepted"
        assert (await store.get(HEX)).status == TaskStatus.pending
        assert downloader.calls == []
        request = IngestRequest(event_id="mac-new", kind=IngestKind.magnet, value=MAGNET)
        responses = await asyncio.gather(
            service.handle_event(request),
            service.handle_event(request),
            service.handle_event(request.model_copy(update={"event_id": "mac-other"})),
        )
        assert all(response["ok"] for response in responses)
        assert len(downloader.calls) == 1
        assert (await store.get(HEX)).status == TaskStatus.queued
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_active_url_reuse_preserves_each_sources_download_semantics(tmp_path):
    service, _, jobs, _, manager = build_auto(tmp_path)
    try:
        web = await service.ingest_url(ROOT_URL, source="ui", auto_start=False)
        mac = await service.ingest_url(ROOT_URL, source="mac", auto_start=False)
        assert mac["job_id"] != web["job_id"]
        assert (await jobs.get(web["job_id"])).source == "ui"
        assert (await jobs.get(mac["job_id"])).source == "mac"
        for source, original in [("ui", web), ("mac", mac)]:
            repeated = await service.ingest_url(ROOT_URL, source=source, auto_start=False)
            assert repeated["job_id"] == original["job_id"]
            assert repeated["status"] == "accepted"
            assert "复用同一任务" in repeated["reason"]
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_bridge_failure_marks_crawl_error_and_retry_uses_existing_item(tmp_path):
    service, store, jobs, downloader, manager = build_auto(
        tmp_path,
        crawler=RecordingCrawler([found_event(HEX, "Movie.2160p")]),
        downloader=RecordingDownloader(success=False),
    )
    try:
        result = await service.ingest_url(ROOT_URL, source="mac")
        await manager.drain()
        assert (await jobs.get(result["job_id"])).status == "error"
        assert "桥接不可用" in (await jobs.get(result["job_id"])).reason
        assert (await store.get(HEX)).status == TaskStatus.error
        downloader.success = True
        assert (await service.retry_job(result["job_id"]))["ok"]
        await manager.drain()
        assert (await jobs.get(result["job_id"])).status == "done"
        assert (await store.get(HEX)).status == TaskStatus.queued
        assert len(downloader.calls) == 2
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initial_classification", "submission_classification", "bridge"])
async def test_cancellation_never_finishes_job_or_strands_item(tmp_path, phase):
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingClassifier(LocalClassifier):
        async def classify_stream_batch(self, items, on_result=None):
            if phase == "submission_classification":
                entered.set()
                await release.wait()
            await super().classify_stream_batch(items, on_result=on_result)

    class BlockingDownloader(RecordingDownloader):
        async def add_magnet(self, magnet, category, save_path):
            if phase == "bridge":
                entered.set()
                await release.wait()
            return await super().add_magnet(magnet, category, save_path)

    bus = MessageBus()
    service, store, jobs, downloader, manager = build_auto(
        tmp_path,
        crawler=RecordingCrawler([found_event(HEX, "Movie.2160p")]),
        classifier=BlockingClassifier(),
        downloader=BlockingDownloader(),
        bus=bus,
    )
    # 分类开始事件处取消也要清理，不能只保护分类器 await。
    if phase == "initial_classification":
        from magnet_harvester.bus import EventType

        async def block_started(event):
            if event.data["item"]["status"] == "classifying":
                entered.set()
                await release.wait()

        bus.subscribe(EventType.STORE_CHANGED, block_started)
    try:
        result = await service.ingest_url(ROOT_URL, source="mac")
        await asyncio.wait_for(entered.wait(), timeout=2)
        await service.shutdown()
        assert (await jobs.get(result["job_id"])).status == "queued"
        assert (await store.get(HEX)).status in {TaskStatus.pending, TaskStatus.error}
        assert downloader.calls == []
    finally:
        release.set()
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_submission_classification_failure_marks_crawl_error_without_download(tmp_path):
    class SubmissionFailure(LocalClassifier):
        async def classify_stream_batch(self, items, on_result=None):
            raise ValueError("提交前分类失败")

    service, store, jobs, downloader, manager = build_auto(
        tmp_path,
        crawler=RecordingCrawler([found_event(HEX, "Movie.2160p")]),
        classifier=SubmissionFailure(),
    )
    try:
        result = await service.ingest_url(ROOT_URL, source="mac")
        await manager.drain()
        assert (await jobs.get(result["job_id"])).status == "error"
        assert "提交前分类失败" in (await jobs.get(result["job_id"])).reason
        assert (await store.get(HEX)).status == TaskStatus.pending
        assert downloader.calls == []
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [IngestKind.torrent_url, IngestKind.url])
async def test_mac_torrent_url_converts_then_uses_same_submission_flow(tmp_path, monkeypatch, kind):
    from magnet_harvester.services import ingest as module
    from tests.test_torrent_ingest import HASH, TORRENT

    service, store, _, downloader, manager = build_auto(tmp_path)
    original_client = httpx.AsyncClient

    async def admit(self, url):
        return url

    monkeypatch.setattr(module.CrawlTargetAdmission, "admit", admit)
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=TORRENT)),
            **kwargs,
        ),
    )
    try:
        result = await service.handle_event(
            IngestRequest(event_id="torrent", kind=kind, value="https://example.com/a.torrent")
        )
        assert result["ok"]
        item = await store.get(HASH)
        assert item.status == TaskStatus.queued
        assert downloader.calls == [(item.magnet, item.category, item.save_path)]
    finally:
        await service.shutdown()
        await manager.shutdown()
