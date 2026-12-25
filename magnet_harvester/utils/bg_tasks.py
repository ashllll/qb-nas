"""
BGTaskManager — wraps asyncio.create_task with exception logging, O(1) OrderedDict
snapshot eviction, and UTC-aware ISO timestamps.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from dataclasses import dataclass

from magnet_harvester.utils.timeutil import iso_utc, utc_now

log = logging.getLogger(__name__)


@dataclass
class TaskSnapshot:
    task_id: str
    name: str
    status: str = "running"
    error: str | None = None
    created_at: str = ""
    finished_at: str | None = None

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "status": self.status,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class BGTaskManager:
    """Owns detached tasks from creation through application shutdown."""

    MAX_COMPLETED_SNAPSHOTS: int = 500

    def __init__(self):
        self._tasks: set[asyncio.Task] = set()
        self._task_ids: dict[asyncio.Task, str] = {}
        self._snapshots: OrderedDict[str, TaskSnapshot] = OrderedDict()
        self._completed_order: OrderedDict[str, None] = OrderedDict()
        self._closing = False

    def create(self, coro, name: str | None = None) -> asyncio.Task:
        if self._closing:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            raise RuntimeError("background task manager is shutting down")
        task_name = name or "background-task"
        task = asyncio.create_task(coro, name=task_name)
        task_id = uuid.uuid4().hex
        try:
            task.task_id = task_id
        except AttributeError:
            pass
        self._tasks.add(task)
        self._task_ids[task] = task_id
        self._snapshots[task_id] = TaskSnapshot(
            task_id=task_id,
            name=task_name,
            created_at=iso_utc(utc_now()),
        )
        task.add_done_callback(self._on_done)
        return task

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    def get_task(self, task_id: str) -> dict | None:
        snapshot = self._snapshots.get(task_id)
        if snapshot is None:
            return None
        return snapshot.as_dict()

    async def shutdown(self) -> None:
        self._closing = True
        tasks = list(self._tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=10.0,
                )
            except asyncio.TimeoutError:
                log.error(
                    "后台任务关闭超时（%d 个任务未在 10 秒内完成），强制取消并等待", len(tasks)
                )
                for task in tasks:
                    if not task.done():
                        task.cancel()
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True),
                        timeout=5.0,
                    )
                except asyncio.TimeoutError:
                    log.error("强制取消后仍有 %d 个任务未在 5 秒内完成，放弃等待", len(tasks))

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        task_id = self._task_ids.pop(task, None)
        snapshot = self._snapshots.get(task_id or "")
        if snapshot is not None:
            snapshot.finished_at = iso_utc(utc_now())
            if task_id:
                self._completed_order[task_id] = None

        if task.cancelled():
            if snapshot is not None:
                snapshot.status = "cancelled"
            self._cleanup_snapshots()
            return

        exc = task.exception()
        if exc is not None:
            if snapshot is not None:
                snapshot.status = "failed"
                snapshot.error = str(exc)
            log.error(f"后台任务 [{task.get_name()}] 异常: {exc}", exc_info=exc)
            self._cleanup_snapshots()
            return

        if snapshot is not None:
            snapshot.status = "completed"
        self._cleanup_snapshots()

    def _cleanup_snapshots(self) -> None:
        """O(1) 淘汰最旧已完成快照（OrderedDict FIFO），永不触发 O(N log N) 重排。"""
        while len(self._snapshots) > self.MAX_COMPLETED_SNAPSHOTS and self._completed_order:
            oldest_id, _ = self._completed_order.popitem(last=False)
            self._snapshots.pop(oldest_id, None)

    @staticmethod
    def spawn(coro, *, task_manager=None, name: str | None = None) -> asyncio.Task:
        """Create a background task, optionally tracked by a BGTaskManager."""
        if task_manager is not None:
            try:
                return task_manager.create(coro, name=name)
            except RuntimeError:
                close = getattr(coro, "close", None)
                if close is not None:
                    close()
                raise
        task = asyncio.create_task(coro, name=name)
        task.add_done_callback(_log_task_exception)
        return task


def _log_task_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            log.error("后台任务 [%s] 异常: %s", task.get_name(), exc, exc_info=exc)
