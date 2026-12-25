"""JobStore 的异步外壳：写库不占事件循环，update 只开一条连接。"""

from __future__ import annotations

import asyncio

from magnet_harvester.jobs import AsyncJobStore, CrawlJob, JobStatus, JobStore


def test_update_reads_back_over_one_connection(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs.db")
    store.create(CrawlJob(job_id="j1", url="https://example.com/a", status=JobStatus.queued))

    connects = 0
    original = store._db.sync_write_tx

    def counting_tx():
        nonlocal connects
        connects += 1
        return original()

    monkeypatch.setattr(store._db, "sync_write_tx", counting_tx)
    updated = store.update("j1", status=JobStatus.running)

    assert updated is not None and updated.status == JobStatus.running
    assert connects == 1, "update 应在单事务里完成更新并读回，而不是再开一条事务调 get()"


async def test_async_job_store_keeps_event_loop_free(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs.db")
    jobs = AsyncJobStore(store)
    try:

        async def slow_a_get_event(event_id: str):
            await asyncio.sleep(0.15)
            return None

        monkeypatch.setattr(store, "a_get_event", slow_a_get_event)
        task = asyncio.create_task(jobs.get_event("e1"))
        await asyncio.sleep(0.02)
        assert not task.done(), "AsyncJobStore 异步查询不得阻塞事件循环"
        assert await task is None
    finally:
        await store.close()
