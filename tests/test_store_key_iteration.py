"""
P0-1: Store 键遍历崩溃测试

缺陷: get_hashes_by_prefix 直接迭代 self._items 的 keys，
      并发修改时触发 RuntimeError: dictionary changed size during iteration
修复: 使用 list(self._items.keys()) 创建快照后再迭代
"""

import asyncio
import pytest
from magnet_harvester.store import InMemoryItemStore
from magnet_harvester.models import MagnetItem, TaskStatus


def make_item(hash_val: str) -> MagnetItem:
    return MagnetItem(
        hash=hash_val,
        name=f"Test {hash_val}",
        magnet=f"magnet:?xt=urn:btih:{hash_val}",
        status=TaskStatus.pending,
    )


@pytest.mark.asyncio
async def test_concurrent_list_and_mutations_do_not_crash():
    """模拟并发 add/remove 时 list 与 page_after_hash 不崩溃。"""
    store = InMemoryItemStore()

    for i in range(100):
        await store.add(make_item(f"abc{i:03d}"))

    async def reader():
        for _ in range(100):
            await store.list(limit=50)
            await store.page_after_hash(limit=50)
            await asyncio.sleep(0)

    async def writer():
        for i in range(100):
            await store.add(make_item(f"xyz{i:03d}"))
            await store.remove(f"abc{i % 100:03d}")
            await asyncio.sleep(0)

    await asyncio.gather(reader(), writer())


@pytest.mark.asyncio
async def test_search_and_list_basic():
    """基本检索与列表功能测试。"""
    store = InMemoryItemStore()
    await store.add(make_item("abcdef123"))
    await store.add(make_item("abcxyz789"))
    await store.add(make_item("bbb000000"))

    result = await store.search("abc")
    assert len(result) == 2
    assert {item.hash for item in result} == {"abcdef123", "abcxyz789"}

    assert len(await store.search("bbb")) == 1
    assert await store.search("zzz") == []
