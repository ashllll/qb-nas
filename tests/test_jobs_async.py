"""JobStore 原生异步持久化：单事务 UPDATE RETURNING + 非阻塞查询 + 状态快照。"""

from __future__ import annotations

import asyncio

import pytest

from magnet_harvester.jobs import CrawlJob, JobStatus, JobStore


@pytest.mark.asyncio
async def test_update_reads_back_over_one_transaction(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs.db")
    try:
        await store.create(
            CrawlJob(job_id="j1", url="https://example.com/a", status=JobStatus.queued)
        )
        tx_count = 0
        original = store._db.write_tx

        def counting_tx():
            nonlocal tx_count
            tx_count += 1
            return original()

        monkeypatch.setattr(store._db, "write_tx", counting_tx)
        updated = await store.update("j1", status=JobStatus.running)
        assert updated is not None and updated.status == JobStatus.running
        assert tx_count == 1, "update 应在单事务里完成 UPDATE RETURNING"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_job_store_keeps_event_loop_free_and_snapshots_in_one_tx(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs.db")
    try:
        await store.create(
            CrawlJob(job_id="j1", url="https://example.com/a", status=JobStatus.queued)
        )
        await store.record_event(
            event_id="e1", kind="url", value_hash="abc", status="accepted", job_id="j1"
        )
        read_txs = 0
        orig_read = store._db.read_tx

        def counting_read():
            nonlocal read_txs
            read_txs += 1
            return orig_read()

        monkeypatch.setattr(store._db, "read_tx", counting_read)
        counts, jobs, events, last_at = await store.status_snapshot(job_limit=10, event_limit=5)
        assert read_txs == 1
        assert counts["total"] == 1
        assert len(jobs) == 1
        assert len(events) == 1
        assert last_at == events[0].created_at

        task = asyncio.create_task(store.get_event("e1"))
        await asyncio.sleep(0)
        rec = await task
        assert rec is not None and rec.event_id == "e1"
    finally:
        await store.close()
