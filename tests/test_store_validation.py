"""
TDD 循环 1: Pydantic 模型更新与存储一致性
验证 ItemStore.update() 通过 Pydantic 验证保持类型安全
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.models import TaskStatus
from magnet_harvester.store import InMemoryItemStore
from tests.fixtures import make_item


# ═══════════════════════════════════════════════════
# 示踪弹: update() 应拒绝非法 status 字符串
# ═══════════════════════════════════════════════════


async def test_update_rejects_invalid_status_string():
    """传入非法 status 字符串时，update() 应返回 None，不修改原对象"""
    store = InMemoryItemStore()
    item = make_item("TEST01")
    await store.add(item)

    assert (await store.get("TEST01")).status == TaskStatus.pending

    result = await store.update("TEST01", status="not_a_real_status")

    assert result is None
    assert (await store.get("TEST01")).status == TaskStatus.pending


async def test_update_accepts_valid_task_status():
    """传入合法的 TaskStatus Enum 时，update() 应成功更新"""
    store = InMemoryItemStore()
    item = make_item("TEST02")
    await store.add(item)

    result = await store.update("TEST02", status=TaskStatus.downloading)
    assert result is not None
    assert (await store.get("TEST02")).status == TaskStatus.downloading


async def test_update_accepts_valid_status_string():
    """传入合法的 status 字符串时，Pydantic 应自动转换为 TaskStatus"""
    store = InMemoryItemStore()
    item = make_item("TEST03")
    await store.add(item)

    result = await store.update("TEST03", status="downloading")
    assert result is not None
    assert (await store.get("TEST03")).status == TaskStatus.downloading


async def test_update_rejects_invalid_progress():
    """传入非法 progress 值（如字符串）时，update() 应返回 None"""
    store = InMemoryItemStore()
    item = make_item("TEST04")
    await store.add(item)

    result = await store.update("TEST04", progress="not_a_number")
    assert result is None
    assert (await store.get("TEST04")).progress == 0.0


async def test_update_creates_new_instance():
    """update() 应通过 model_copy() 创建新实例，保持不可变性"""
    store = InMemoryItemStore()
    item = make_item("TEST05")
    await store.add(item)

    original = await store.get("TEST05")
    await store.update("TEST05", category="电影")
    updated = await store.get("TEST05")

    assert updated is not original
    assert original.category is None
    assert updated.category == "电影"


async def test_update_rejects_unknown_fields():
    """传入 MagnetItem 不存在的字段时，update() 应返回 None"""
    store = InMemoryItemStore()
    item = make_item("TEST06")
    await store.add(item)

    result = await store.update("TEST06", not_a_field="value")
    assert result is None


async def test_update_multiple_fields_atomic():
    """同时更新多个字段时，如果任一字段非法，全部不应生效"""
    store = InMemoryItemStore()
    item = make_item("TEST07")
    await store.add(item)

    result = await store.update("TEST07", category="电影", status="bad_status")

    assert result is None
    assert (await store.get("TEST07")).category is None
    assert (await store.get("TEST07")).status == TaskStatus.pending


if __name__ == "__main__":
    test_update_rejects_invalid_status_string()
    print("[PASS] test_update_rejects_invalid_status_string")

    test_update_accepts_valid_task_status()
    print("[PASS] test_update_accepts_valid_task_status")

    test_update_accepts_valid_status_string()
    print("[PASS] test_update_accepts_valid_status_string")

    test_update_rejects_invalid_progress()
    print("[PASS] test_update_rejects_invalid_progress")

    test_update_creates_new_instance()
    print("[PASS] test_update_creates_new_instance")

    test_update_rejects_unknown_fields()
    print("[PASS] test_update_rejects_unknown_fields")

    test_update_multiple_fields_atomic()
    print("[PASS] test_update_multiple_fields_atomic")

    print("\n=== TDD Loop 1: All store validation tests passed! ===")
