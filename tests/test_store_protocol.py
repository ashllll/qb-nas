"""
测试 ItemStore 协议 — 验证 InMemoryItemStore 和 FakeStore 都符合协议
"""

import sys
import os

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.store import (
    InMemoryItemStore,
    ItemStore,
    SQLiteItemStore,
    StoreStats,
)
from tests.fixtures import make_item


def test_protocol_is_defined():
    """确保 ItemStore 协议存在且可导入"""
    assert ItemStore is not None
    assert hasattr(ItemStore, "add")
    assert hasattr(ItemStore, "get")
    assert hasattr(ItemStore, "update")
    assert hasattr(ItemStore, "remove")
    assert hasattr(ItemStore, "list")
    assert hasattr(ItemStore, "search")


def test_async_protocol_rejects_runtime_member_name_checks():
    """Runtime Protocol checks cannot prove that same-named methods are async."""
    with pytest.raises(TypeError):
        isinstance(InMemoryItemStore(), ItemStore)


# ── 行为测试（在协议上运行，任何实现都应通过） ──


async def run_store_tests(store_factory):
    """针对 ItemStore 协议的通用测试套件"""
    store = store_factory()

    # add + get
    item = make_item("AAAA")
    assert await store.add(item) is True
    assert await store.get("AAAA") is not None
    assert (await store.get("AAAA")).hash == "AAAA"

    # dedup
    assert await store.add(item) is False

    # update 返回写入后的最新条目
    updated = await store.update("AAAA", category="电影")
    assert updated is not None and updated.category == "电影"
    assert (await store.get("AAAA")).category == "电影"

    # update non-existent
    assert await store.update("ZZZZ", category="其他") is None

    # remove
    item2 = make_item("BBBB")
    await store.add(item2)
    assert await store.remove("BBBB") is True
    assert await store.get("BBBB") is None

    # remove non-existent
    assert await store.remove("ZZZZ") is False

    # count
    assert await store.count() == 1  # only AAAA remains

    # search
    item3 = make_item("CCCC", name="Avengers Movie")
    await store.add(item3)
    results = await store.search("avengers")
    assert len(results) == 1

    # list by category
    assert await store.update("CCCC", category="电影") is not None
    results = await store.list(category="电影")
    assert len(results) >= 1

    # list by status
    results = await store.list(status="pending")
    assert len(results) >= 1

    # stats
    stats = await store.stats()
    assert stats.total >= 1
    assert isinstance(stats, StoreStats)

    # clear
    await store.clear()
    assert await store.count() == 0


@pytest.mark.asyncio
async def test_inmemory_behaviors():
    await run_store_tests(InMemoryItemStore)


@pytest.mark.asyncio
async def test_search_nonpositive_limit_is_consistent_across_adapters(tmp_path):
    async def seed(store):
        await store.add(make_item("AAAA", name="Matrix A"))
        await store.add(make_item("BBBB", name="Matrix B"))
        return store

    stores = [
        await seed(InMemoryItemStore()),
        await seed(SQLiteItemStore(tmp_path / "search.db")),
    ]

    for store in stores:
        assert await store.search("matrix", limit=0) == []
        assert await store.search("matrix", limit=-1) == []


@pytest.mark.asyncio
async def test_query_items_page_boundary_values_are_consistent_across_adapters(tmp_path):
    async def seed(store):
        await store.add(make_item("BBBB", name="Bravo"))
        await store.add(make_item("AAAA", name="Alpha"))
        return store

    stores = [
        await seed(InMemoryItemStore()),
        await seed(SQLiteItemStore(tmp_path / "page.db")),
    ]

    for store in stores:
        total, items, next_cur, _ = await store.query_items_page(limit=0, order="name")
        assert total == 2
        assert items == []
        assert next_cur is None

        total, items, next_cur, _ = await store.query_items_page(limit=-1, order="name")
        assert total == 2
        assert items == []
        assert next_cur is None

        total, items, next_cur, _ = await store.query_items_page(limit=1, order="name")
        assert total == 2
        assert [item.name for item in items] == ["Alpha"]
        assert next_cur is not None


@pytest.mark.asyncio
async def test_list_returns_sorted_top_n():
    """小 limit 查询按名称大小写不敏感顺序返回前 N 条。"""
    store = InMemoryItemStore()
    await store.add(make_item("CCCC", name="Charlie"))
    await store.add(make_item("AAAA", name="Alpha"))
    await store.add(make_item("BBBB", name="Bravo"))

    results = await store.list(limit=2)

    assert [item.name for item in results] == ["Alpha", "Bravo"]


@pytest.mark.asyncio
async def test_fakestore_behaviors():
    from magnet_harvester.store import FakeStore

    await run_store_tests(FakeStore)


if __name__ == "__main__":
    test_protocol_is_defined()
    test_async_protocol_rejects_runtime_member_name_checks()
    test_inmemory_behaviors()
    test_fakestore_behaviors()
    print("=== ItemStore Protocol tests passed! ===")
