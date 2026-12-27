"""
P2-24: Agent 工具路径测试 (UserActionExecutor)
"""

import pytest
from magnet_harvester.transitions import ClassificationTransitions
from magnet_harvester.store import InMemoryItemStore
from magnet_harvester.bus import MessageBus
from magnet_harvester.models import MagnetItem, TaskStatus


def make_item(hash_val: str) -> MagnetItem:
    return MagnetItem(
        hash=hash_val,
        name=f"Test {hash_val}",
        magnet=f"magnet:?xt=urn:btih:{hash_val}",
        status=TaskStatus.pending,
        category="其他",
        save_path="其他",
    )


@pytest.mark.asyncio
async def test_reclassify_item_updates_category_and_save_path():
    """验证手动分类正确更新 category、save_path 与 category_locked"""
    store = InMemoryItemStore()
    bus = MessageBus()
    classification = ClassificationTransitions(store=store, bus=bus)

    await store.add(make_item("abc123def"))

    ok = await classification.manually_classified("abc123def", "电影")
    assert ok is True

    item = await store.get("abc123def")
    assert item is not None
    assert item.category == "电影"
    assert item.save_path == "电影"
    assert item.category_locked is True


@pytest.mark.asyncio
async def test_manual_reclassify_does_not_overwrite_concurrent_save_path():
    class ConcurrentPathStore(InMemoryItemStore):
        async def update(self, hash_key: str, **fields) -> MagnetItem | None:
            await InMemoryItemStore.update(self, hash_key, save_path="/concurrent")
            return await InMemoryItemStore.update(self, hash_key, **fields)

        async def update_if_status(
            self, hash_key, expected_statuses, **fields
        ) -> MagnetItem | None:
            await InMemoryItemStore.update(self, hash_key, save_path="/concurrent")
            return await InMemoryItemStore.update_if_status(
                self,
                hash_key,
                expected_statuses,
                **fields,
            )

    store = ConcurrentPathStore()
    bus = MessageBus()
    transitions = ClassificationTransitions(store=store, bus=bus)
    await store.add(make_item("concurrent-path"))

    assert await transitions.manually_classified("concurrent-path", "电影") is True
    current = await store.get("concurrent-path")
    assert current is not None
    assert current.category == "电影"
    assert current.save_path == "电影"
    assert current.category_locked is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        TaskStatus.classifying,
        TaskStatus.adding,
        TaskStatus.queued,
        TaskStatus.downloading,
        TaskStatus.success,
    ],
)
async def test_manual_reclassify_rejects_non_editable_states(status):
    store = InMemoryItemStore()
    bus = MessageBus()
    transitions = ClassificationTransitions(store=store, bus=bus)
    item = make_item(f"blocked-{status.value}").model_copy(update={"status": status})
    await store.add(item)

    assert await transitions.manually_classified(item.hash, "电影") is False
    saved = await store.get(item.hash)
    assert saved is not None and saved.category == "其他"
