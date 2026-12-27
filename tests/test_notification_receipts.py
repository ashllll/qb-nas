"""通知只相信下载状态/持久回执，不能把入库、重复或任务结束当提交成功。"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from magnet_harvester.jobs import CrawlJob, JobStore
from magnet_harvester.models import IngestKind, IngestRequest, MagnetItem, TaskStatus
from magnet_harvester.store import SQLiteItemStore
from tests.fixtures import asgi_client
from tests.test_ingest_api import API_KEY, make_app, post_ingest
from tests.test_ingest_auto_download import build_auto
from tests.test_ingest_service import HEX, MAGNET, ROOT_URL, RecordingCrawler, found_event


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(TaskStatus))
async def test_direct_and_replayed_event_report_current_state_not_acceptance(tmp_path, status):
    service, store, jobs, downloader, manager = build_auto(tmp_path)
    request = IngestRequest(event_id="live-state", kind=IngestKind.magnet, value=MAGNET)
    try:
        first = await service.handle_event(request)
        assert first["status"] == "accepted"
        assert first["download_status"] == "queued"
        await store.update(HEX, status=status)
        replay = await service.handle_event(request)
        assert replay["status"] == "duplicate"
        assert replay["download_status"] == status.value
        assert len(downloader.calls) == 1
        assert (await jobs.get_event(request.event_id)).item_id == HEX
        await store.remove(HEX)
        assert (await service.handle_event(request))["download_status"] is None
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.adding,
        TaskStatus.classifying,
        TaskStatus.queued,
        TaskStatus.downloading,
        TaskStatus.paused,
        TaskStatus.success,
    ],
)
async def test_new_duplicate_does_not_invent_submission(tmp_path, status):
    service, store, _, downloader, manager = build_auto(tmp_path)
    await store.add(MagnetItem(hash=HEX, magnet=MAGNET, name="Existing", status=status))
    try:
        result = await service.handle_event(
            IngestRequest(event_id="duplicate", kind=IngestKind.magnet, value=MAGNET)
        )
        assert result["status"] == "duplicate"
        assert result["download_status"] == status.value
        assert downloader.calls == []
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_old_accepted_event_pending_item_is_not_submission_proof(tmp_path):
    service, store, jobs, downloader, manager = build_auto(tmp_path)
    await store.add(MagnetItem(hash=HEX, magnet=MAGNET, name="Legacy", status=TaskStatus.pending))
    await jobs.record_event(
        event_id="old", kind="magnet", value_hash="", status="accepted", item_id=HEX
    )
    try:
        response = await service.handle_event(
            IngestRequest(event_id="old", kind=IngestKind.magnet, value=MAGNET)
        )
        assert response["download_status"] == "pending"
        assert response["status"] == "duplicate"
        assert downloader.calls == []
    finally:
        await service.shutdown()
        await manager.shutdown()


def test_http_contract_keeps_failures_and_adds_proof_fields(tmp_path):
    app, ctx = make_app(tmp_path)
    with asgi_client(app) as client:
        ctx.core.qbit.success = False
        assert post_ingest(client, "magnet", MAGNET).status_code == 503
        ctx.core.qbit.success = True
        assert post_ingest(client, "magnet", MAGNET).json()["download_status"] == "queued"
        rejected = post_ingest(client, "magnet", "magnet:?dn=invalid", event_id="bad").json()
        conflict = post_ingest(client, "magnet", "magnet:?dn=other").json()
        for response in (rejected, conflict):
            assert response["ok"] is False
            assert response["download_status"] is None
        url = post_ingest(client, "url", ROOT_URL, event_id="url").json()
        assert url["download_status"] is None
        job = client.get(f"/api/v1/jobs/{url['job_id']}", headers={"X-API-Key": API_KEY}).json()
        assert job["submitted"] == 0
        assert job["submission_unknown"] is False
        assert "已确认提交下载 0 条" in job["submission_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["mac", "ui"])
async def test_job_counts_confirmed_unique_items_separately_from_library(tmp_path, source):
    service, store, jobs, downloader, manager = build_auto(
        tmp_path, crawler=RecordingCrawler([found_event(HEX, "One")] * 2)
    )
    try:
        created = await service.ingest_url(ROOT_URL, source=source, auto_start=False)
        await service._run_job(created["job_id"])
        job = await service.get_job(created["job_id"])
        assert job["added"] == 1
        assert job["duplicates"] == 1
        assert job["submitted"] == (1 if source == "mac" else 0)
        assert job["submission_unknown"] is False
        assert len(downloader.calls) == (1 if source == "mac" else 0)
        assert (await jobs.get(created["job_id"])).submitted == job["submitted"]
        assert (await store.get(HEX)).status == (
            TaskStatus.queued if source == "mac" else TaskStatus.pending
        )
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_partial_failure_retains_earlier_receipt_and_error(tmp_path):
    service, _, jobs, downloader, manager = build_auto(tmp_path)

    class PartialCrawler(RecordingCrawler):
        async def crawl(self, url, depth=1):
            yield found_event(HEX, "First")
            downloader.success = False
            yield found_event("A" * 40, "Second")

    service._crawler = PartialCrawler([])
    try:
        created = await service.ingest_url(ROOT_URL, auto_start=False)
        await service._run_job(created["job_id"])
        result = await service.get_job(created["job_id"])
        assert result["status"] == "error"
        assert result["submitted"] == 1
        assert "桥接不可用" in result["reason"]
        assert "抓取失败" in result["submission_summary"]
        assert "已确认提交下载 1 条" in result["submission_summary"]
        fresh_jobs = JobStore(tmp_path / "auto-jobs.db")
        assert (await fresh_jobs.get(created["job_id"])).submitted == 1
        await fresh_jobs.dispose()
        assert (await jobs.get(created["job_id"])).submitted_hashes == [HEX]
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("events", [[], [{"type": "error", "reason": "blocked", "msg": "blocked"}]])
async def test_no_result_and_page_errors_never_prove_submission(tmp_path, events):
    service, _, _, _, manager = build_auto(tmp_path, crawler=RecordingCrawler(events))
    try:
        created = await service.ingest_url(ROOT_URL, auto_start=False)
        await service._run_job(created["job_id"])
        result = await service.get_job(created["job_id"])
        assert result["status"] == "done"
        assert result["submitted"] == 0
        assert result["submission_unknown"] is False
        assert "没有找到磁力" in result["submission_summary"]
        assert bool(result["errors"]) == bool(events)
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted_status", ["running", "queued"])
async def test_reopened_job_keeps_unique_receipts_across_resume_and_retry(
    tmp_path, interrupted_status
):
    item_path = tmp_path / "items.db"
    service, _, jobs, downloader, manager = build_auto(
        tmp_path,
        store=SQLiteItemStore(item_path),
        crawler=RecordingCrawler([found_event(HEX, "First")]),
    )
    created = await service.ingest_url(ROOT_URL, auto_start=False)
    await service._run_job(created["job_id"])
    await jobs.update(created["job_id"], status=interrupted_status)
    await service.shutdown()
    await manager.shutdown()

    restarted, _, reopened, _, new_manager = build_auto(
        tmp_path,
        store=SQLiteItemStore(item_path),
        crawler=RecordingCrawler([found_event(HEX, "First"), found_event("A" * 40, "Second")]),
        downloader=downloader,
    )
    try:
        assert await restarted.resume_pending() == 1
        await new_manager.drain()
        result = await restarted.get_job(created["job_id"])
        assert result["submitted"] == 2
        assert result["added"] == 1  # Existing counters remain per-attempt library counts.
        assert result["duplicates"] == 1
        assert result["submission_unknown"] is (interrupted_status == "running")
        assert len(downloader.calls) == 2
        assert (await restarted.retry_job(created["job_id"]))["ok"]
        await new_manager.drain()
        assert (await reopened.get(created["job_id"])).submitted == 2
        assert len(downloader.calls) == 2
    finally:
        await restarted.shutdown()
        await new_manager.shutdown()


@pytest.mark.asyncio
async def test_shutdown_preserves_proof_but_marks_incomplete_coverage(tmp_path):
    entered = asyncio.Event()
    release = asyncio.Event()

    class WaitingCrawler(RecordingCrawler):
        async def crawl(self, url, depth=1):
            yield found_event(HEX, "First")
            entered.set()
            await release.wait()

    service, _, jobs, _, manager = build_auto(tmp_path, crawler=WaitingCrawler([]))
    try:
        created = await service.ingest_url(ROOT_URL)
        await asyncio.wait_for(entered.wait(), timeout=2)
        await service.shutdown()
        job = await jobs.get(created["job_id"])
        assert job.status == "queued"
        assert job.submitted == 1
        assert job.submission_unknown is True
    finally:
        release.set()
        await service.shutdown()
        await manager.shutdown()


async def test_legacy_database_migration_does_not_infer_receipts_from_added(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE crawl_jobs (
            job_id TEXT PRIMARY KEY, batch_id TEXT, url TEXT, depth INTEGER,
            status TEXT, source TEXT, reason TEXT, message TEXT, found INTEGER,
            added INTEGER, duplicates INTEGER, pages INTEGER, browser_used INTEGER,
            first_item_ms INTEGER, elapsed_ms INTEGER, errors TEXT, attempts INTEGER,
            created_at TEXT, started_at TEXT, finished_at TEXT, updated_at TEXT
        )""")
        db.execute(
            "INSERT INTO crawl_jobs (job_id, url, status, added) VALUES ('old', ?, 'done', 99)",
            (ROOT_URL,),
        )
    jobs = JobStore(path)
    job = (await jobs.get("old")).as_dict()
    assert job["added"] == 99
    assert job["submitted"] == 0
    assert job["submission_unknown"] is True
    assert "未知" in job["submission_summary"]
    reopened = JobStore(path)
    assert (await reopened.get("old")).submitted == 0
    await jobs.dispose()
    await reopened.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_interruption_between_submission_and_receipt_is_explicitly_unknown(
    tmp_path, monkeypatch, cancelled
):
    service, store, jobs, _, manager = build_auto(
        tmp_path, crawler=RecordingCrawler([found_event(HEX, "First")])
    )
    update = service._jobs.update

    async def interrupt_receipt(job_id, **fields):
        if "submitted_hashes" in fields:
            if cancelled:
                raise asyncio.CancelledError
            raise RuntimeError("receipt write interrupted")
        return await update(job_id, **fields)

    monkeypatch.setattr(service._jobs, "update", interrupt_receipt)
    try:
        created = await service.ingest_url(ROOT_URL, auto_start=False)
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await service._run_job(created["job_id"])
        else:
            await service._run_job(created["job_id"])
        assert (await store.get(HEX)).status == TaskStatus.queued
        job = await jobs.get(created["job_id"])
        assert job.submitted == 0
        assert job.submission_unknown is True
        assert job.status == ("queued" if cancelled else "error")
    finally:
        await service.shutdown()
        await manager.shutdown()


async def test_exhausted_restart_preserves_proof_without_claiming_complete_coverage(tmp_path):
    jobs = JobStore(tmp_path / "jobs.db")
    await jobs.create(
        CrawlJob(
            job_id="stale",
            url=ROOT_URL,
            status="running",
            attempts=2,
            submitted_hashes=[HEX, HEX],
            submission_unknown=False,
        )
    )
    assert await jobs.claim_resumable(max_attempts=2) == []
    job = await jobs.get("stale")
    assert job.status == "error"
    assert job.submitted == 1
    assert job.submission_unknown is True
    await jobs.dispose()


@pytest.mark.parametrize("raw", ["broken", "{}", '["bad-hash"]', "null"])
async def test_corrupt_receipts_fail_closed(tmp_path, raw):
    path = tmp_path / "jobs.db"
    jobs = JobStore(path)
    await jobs.create(CrawlJob(job_id="corrupt", url=ROOT_URL, submission_unknown=False))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE crawl_jobs SET submitted_hashes=?", (raw,))
    job = await jobs.get("corrupt")
    assert job.submitted == 0
    assert job.submission_unknown is True
    await jobs.dispose()
