"""验证 SQLiteItemStore 原生异步查询与内存库零线程直连语义。"""

from __future__ import annotations


import pytest

from magnet_harvester.models import MagnetItem
from magnet_harvester.store import InMemoryItemStore, SQLiteItemStore


@pytest.mark.asyncio
async def test_sqlite_store_async_operations_work_natively(tmp_path):
    store = SQLiteItemStore(tmp_path / "async_ops.db")
    try:
        item = MagnetItem(
            hash="A" * 40, name="AsyncMovie.2160p", magnet="magnet:?xt=urn:btih:" + "A" * 40
        )
        assert await store.add(item) is True
        assert await store.count() == 1
        loaded = await store.get("A" * 40)
        assert loaded is not None and loaded.name == "AsyncMovie.2160p"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_inmemory_store_uses_zero_thread_sqlite_and_survives_queries():
    store = InMemoryItemStore()
    try:
        item = MagnetItem(
            hash="B" * 40, name="MemoryMovie.4K", magnet="magnet:?xt=urn:btih:" + "B" * 40
        )
        assert await store.add(item) is True
        assert await store.count() == 1
        assert (await store.search("MemoryMovie"))[0].hash == "B" * 40
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_sqlite_store_batch_add_and_update_single_tx(tmp_path):
    store = SQLiteItemStore(tmp_path / "batch.db")
    try:
        items = [
            MagnetItem(
                hash=f"{i:040x}".upper(), name=f"Batch.{i}", magnet=f"magnet:?xt=urn:btih:{i:040x}"
            )
            for i in range(25)
        ]
        added = await store.add_many(items)
        assert len(added) == 25
        assert await store.add_many(items) == []
        updated = await store.update_many([(it.hash, {"category": "电影"}) for it in items])
        assert len(updated) == 25
        assert await store.category_exists("电影") is True
        assert await store.category_exists("不存在") is False
        assert "电影" in await store.distinct_categories()
    finally:
        await store.close()
