"""
P1-8: Bus 内存泄漏测试

缺陷: MessageBus.emit 中 pending 任务只加了无意义的 add_done_callback，
      事件频繁时积累大量未完成任务，导致内存泄漏
修复: 使用 asyncio.wait_for + asyncio.gather 替代 asyncio.wait，
      超时后显式取消 pending 任务
"""

import asyncio
import pytest
from magnet_harvester.bus import MessageBus, Event, EventType


@pytest.mark.asyncio
async def test_emit_cancels_slow_subscribers():
    """验证慢订阅者会被取消，不会无限期运行"""
    bus = MessageBus()
    slow_completed = False

    async def slow_subscriber(event):
        nonlocal slow_completed
        await asyncio.sleep(10.0)  # 远超 5s 超时
        slow_completed = True

    bus.subscribe(None, slow_subscriber)

    await bus.emit(Event(EventType.STORE_CHANGED, {"test": 1}))
    # 给一点时间让取消传播
    await asyncio.sleep(0.1)
    assert not slow_completed, "慢订阅者应被取消"


@pytest.mark.asyncio
async def test_emit_fast_subscribers_complete():
    """验证快订阅者正常完成"""
    bus = MessageBus()
    fast_completed = False

    async def fast_subscriber(event):
        nonlocal fast_completed
        await asyncio.sleep(0.1)
        fast_completed = True

    bus.subscribe(None, fast_subscriber)

    await bus.emit(Event(EventType.STORE_CHANGED, {"test": 1}))
    assert fast_completed, "快订阅者应正常完成"


@pytest.mark.asyncio
async def test_emit_many_events_no_leak():
    """验证高频事件不会积累任务"""
    bus = MessageBus()
    call_count = 0

    async def counting_subscriber(event):
        nonlocal call_count
        await asyncio.sleep(0.05)
        call_count += 1

    bus.subscribe(None, counting_subscriber)

    # 快速发射 50 个事件
    for i in range(50):
        await bus.emit(Event(EventType.STORE_CHANGED, {"test": i}))

    # 等待所有任务完成或取消
    await asyncio.sleep(0.5)
    # 所有事件都应该被处理（因为 0.05s < 5s 超时）
    assert call_count == 50, f"期望 50 次调用，实际 {call_count}"


@pytest.mark.asyncio
async def test_emit_cancelling_caller_cancels_subscribers_without_orphans():
    """TaskGroup 结构化并发：取消 emit() 调用方时，在途订阅者立刻级联取消且零孤儿。"""
    bus = MessageBus()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def subscriber(_event):
        started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    bus.subscribe(EventType.STORE_CHANGED, subscriber)
    emit_task = asyncio.create_task(bus.emit(Event(EventType.STORE_CHANGED, {})))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    emit_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await emit_task
    assert cancelled.is_set()
