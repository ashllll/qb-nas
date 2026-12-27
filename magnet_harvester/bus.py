"""
MessageBus — 类型化事件总线（单订阅者零开销直调，多订阅者 Python 3.11 TaskGroup 结构化并发）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Coroutine, Dict, Iterable, List

log = logging.getLogger(__name__)


class EventType(str, Enum):
    CRAWL_START = "crawl_start"
    CRAWL_PROGRESS = "crawl_progress"
    CRAWL_ERROR = "crawl_error"
    CRAWL_DONE = "crawl_done"
    MAGNET_FOUND = "magnet_found"
    CLASSIFY_START = "classify_start"
    CLASSIFY_DONE = "classify_done"
    CLASSIFY_ALL_DONE = "classify_all_done"
    DOWNLOAD_START = "download_start"
    DOWNLOAD_RESULT = "download_result"
    ERROR = "error"
    STORE_CHANGED = "store_changed"
    ITEMS_BATCH_CHANGED = "items_batch_changed"
    ITEMS_CLEARED = "items_cleared"
    ITEM_REMOVED = "item_removed"
    INGEST_RECEIVED = "ingest_received"
    JOB_UPDATED = "job_updated"


@dataclass
class Event:
    type: EventType
    data: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "type": self.type.value,
            **{k: v for k, v in self.data.items() if k != "type"},
        }


Subscriber = Callable[[Event], Coroutine[object, object, None]]


class _EventDelivery:
    """内部事件投递策略：单订阅者零 TaskGroup 直调，多订阅者有界结构化并发 + 超时取消。"""

    def __init__(self, timeout: float = 5.0, max_concurrent: int = 32):
        self._timeout = timeout
        self._max_concurrent = max(1, int(max_concurrent))

    async def deliver(
        self,
        callbacks: Iterable[Subscriber],
        event: Event,
        label: str = "event",
    ) -> None:
        callback_list = callbacks if isinstance(callbacks, list) else list(callbacks)
        if not callback_list:
            return
        try:
            async with asyncio.timeout(self._timeout):
                if len(callback_list) == 1:
                    await self._safe_call(callback_list[0], event)
                    await asyncio.sleep(0)
                    return
                semaphore = asyncio.Semaphore(self._max_concurrent)

                async def _throttled(cb: Subscriber) -> None:
                    async with semaphore:
                        await self._safe_call(cb, event)

                async with asyncio.TaskGroup() as tg:
                    for cb in callback_list:
                        tg.create_task(_throttled(cb), name=f"bus:{label}")
        except TimeoutError:
            log.warning(
                "MessageBus: 订阅者处理超时（%.1fs），已取消并回收",
                self._timeout,
            )

    @staticmethod
    async def _safe_call(cb: Subscriber, event: Event) -> None:
        try:
            await cb(event)
        except Exception as e:
            log.debug("MessageBus 订阅者异常: %s — %s", event.type.value, e, exc_info=True)


class MessageBus:
    def __init__(self):
        self._subscribers: Dict[EventType, List[Subscriber]] = {}
        self._global_subscribers: List[Subscriber] = []
        self._delivery = _EventDelivery()

    def subscribe(self, event_type: EventType | None, callback: Subscriber):
        if event_type is None:
            self._global_subscribers.append(callback)
        else:
            self._subscribers.setdefault(event_type, []).append(callback)

    def unsubscribe(self, event_type: EventType | None, callback: Subscriber):
        if event_type is None:
            self._global_subscribers = [c for c in self._global_subscribers if c != callback]
        elif event_type in self._subscribers:
            self._subscribers[event_type] = [
                c for c in self._subscribers[event_type] if c != callback
            ]

    async def emit(self, event: Event):
        specific = self._subscribers.get(event.type)
        if not self._global_subscribers and not specific:
            return
        if not specific:
            subscribers = list(self._global_subscribers)
        elif not self._global_subscribers:
            subscribers = list(specific)
        else:
            subscribers = [*self._global_subscribers, *specific]
        await self._delivery.deliver(subscribers, event, label=event.type.value)


class NullBus(MessageBus):
    async def emit(self, event: Event):
        pass
