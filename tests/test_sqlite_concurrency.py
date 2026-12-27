"""SQLite 并发写：两个 store（资源库 + 任务/事件表）共用一个文件，也不能写坏。

常驻服务里至少有三路同时写同一个 ``magnet_items.db``：
- 抓取任务写 crawl_jobs（JobStore）；
- 每发现一条磁力写资源库（ItemStore）；
- 用户点下载 / qB 同步更新状态（ItemStore）。
连接各自独立（短连接），靠 WAL + busy_timeout 撑住并发；这里用线程压一轮，
确认不会出现 "database is locked" 或丢写。
"""

from __future__ import annotations

import asyncio

import pytest

from magnet_harvester.jobs import CrawlJob, JobStore
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.store import SQLiteItemStore

DB_NAME = "shared.db"
WORKERS = 8
ITEMS_PER_WORKER = 40


def _hash(worker: int, index: int) -> str:
    return f"{worker:02X}{index:038X}"


@pytest.mark.asyncio
async def test_concurrent_writes_across_item_and_job_stores(tmp_path):
    db_path = tmp_path / DB_NAME
    items = SQLiteItemStore(db_path)
    jobs = JobStore(db_path)

    async def item_writer(worker: int) -> None:
        for index in range(ITEMS_PER_WORKER):
            hash_key = _hash(worker, index)
            assert await items.add(
                MagnetItem(
                    hash=hash_key,
                    name=f"item-{worker}-{index}",
                    magnet=f"magnet:?xt=urn:btih:{hash_key}",
                )
            )
            assert await items.update(hash_key, category="电影", status=TaskStatus.classifying)
            assert await items.update_if_status(
                hash_key, {TaskStatus.classifying}, status=TaskStatus.pending
            )

    async def job_writer(worker: int) -> None:
        for index in range(ITEMS_PER_WORKER):
            job_id = f"job-{worker}-{index}"
            await jobs.create(CrawlJob(job_id=job_id, url=f"https://example.com/{job_id}"))
            await jobs.update(job_id, status="running", found=index)
            await jobs.record_event(
                event_id=job_id,
                kind="url",
                value_hash=job_id,
                status="accepted",
                job_id=job_id,
            )

    await asyncio.gather(
        *(item_writer(worker) for worker in range(WORKERS)),
        *(job_writer(worker) for worker in range(WORKERS)),
    )

    assert await items.count() == WORKERS * ITEMS_PER_WORKER
    assert (await jobs.counts())["total"] == WORKERS * ITEMS_PER_WORKER

    rows = await items.list(limit=WORKERS * ITEMS_PER_WORKER + 1)
    assert len(rows) == WORKERS * ITEMS_PER_WORKER
    assert all(item.category == "电影" and item.status == TaskStatus.pending for item in rows)
    await items.dispose()
    await jobs.dispose()
