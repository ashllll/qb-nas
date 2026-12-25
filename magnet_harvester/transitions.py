"""
Magnet item lifecycle modules apply state changes and publish events.

Organized into three deep modules: Discovery, Classification, and Download.
All concurrent state mutations use atomic status guards and optimistic locking
(CAS version with bounded retries) to prevent lost updates and zombie states.
"""

from __future__ import annotations

import asyncio
import logging

from magnet_harvester.bus import Event, EventType, MessageBus
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.qbit_client.mapper import TorrentStatusMapper
from magnet_harvester.qbit_client.paths import _safe_fs_segment
from magnet_harvester.store import ItemStore
from magnet_harvester.utils.serializers import item_payload

log = logging.getLogger(__name__)

# 下载失败可写入的来源：除终态外的所有状态
_FAILABLE_STATUSES = frozenset(TaskStatus) - {
    TaskStatus.success,
    TaskStatus.error,
    TaskStatus.skipped,
}
# qB 里消失只不该覆盖「已成功」，其余状态都可以标成 removed
_REMOVABLE_STATUSES = frozenset(TaskStatus) - {TaskStatus.success}

# 乐观锁 CAS 最大重试次数（防止高并发下无界自旋，3 次仍冲突则交由下一同步轮次处理）
_MAX_CAS_RETRIES = 3


class OptimisticLockConflict(RuntimeError):
    """乐观锁 CAS 在有界重试后仍冲突：本轮未提交，不许提前消费 removed_hashes。"""


# ── 共享事件发射辅助 ──────────────────────────


class _TransitionBase:
    """域对象基类：封装 store/bus 依赖和事件发射辅助方法。"""

    def __init__(self, store: ItemStore, bus: MessageBus):
        self._store = store
        self._bus = bus

    async def _emit_item_changed(self, item: MagnetItem | None) -> None:
        if item is not None:
            await self._bus.emit(Event(EventType.STORE_CHANGED, {"item": item_payload(item)}))

    async def _emit_download_result(
        self, item: MagnetItem | None, previous_status: TaskStatus | None = None
    ) -> None:
        if item is None:
            return
        if previous_status is not None and previous_status == item.status:
            return
        is_terminal = item.status in {TaskStatus.success, TaskStatus.error}
        is_new_phase = previous_status in {
            TaskStatus.pending,
            TaskStatus.adding,
            TaskStatus.classifying,
            None,
        }
        if is_terminal or is_new_phase:
            await self._bus.emit(
                Event(
                    EventType.DOWNLOAD_RESULT,
                    {
                        "hash": item.hash,
                        "status": item.status.value,
                        "error_msg": item.error_msg,
                        "progress": item.progress,
                        "torrent_state": item.torrent_state,
                        "updated_at": item.updated_at.isoformat(),
                    },
                )
            )


# ── 域对象 ────────────────────────────────────


class DiscoveryTransitions(_TransitionBase):
    """发现域：磁力链接发现相关的状态转换。"""

    async def found(self, item: MagnetItem) -> bool:
        if not await self._store.add(item):
            return False
        try:
            await self._bus.emit(Event(EventType.MAGNET_FOUND, {"item": item.model_dump()}))
        except Exception:
            log.warning("MAGNET_FOUND emit 失败，item 已持久化 hash=%s", item.hash, exc_info=True)
        return True

    async def cleared(self) -> int:
        count = await self._store.clear()
        await self._bus.emit(Event(EventType.ITEMS_CLEARED, {"count": count}))
        remaining = await self._store.count()
        if remaining > 0:
            log.warning("cleared() 后 store 仍有 %d 个条目（并发写入）", remaining)
        return count

    async def removed(self, hash_key: str) -> bool:
        if not await self._store.remove(hash_key):
            return False
        try:
            await self._bus.emit(Event(EventType.ITEM_REMOVED, {"hash": hash_key}))
        except Exception:
            log.warning("ITEM_REMOVED emit 失败，item 已删除 hash=%s", hash_key, exc_info=True)
        return True


class ClassificationTransitions(_TransitionBase):
    """分类域：分类生命周期相关的状态转换。"""

    async def started(self, hash_key: str) -> bool:
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.pending, TaskStatus.error},
            status=TaskStatus.classifying,
            error_msg=None,
        )
        if item is None:
            return False
        await self._emit_item_changed(item)
        return True

    async def classified(self, hash_key: str, result: dict) -> MagnetItem | None:
        category = result.get("category", "其他")
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.classifying},
            category=category,
            save_path=result.get("save_path", ""),
            status=TaskStatus.pending,
            progress=0.0,
            torrent_state=None,
            error_msg=None,
            category_locked=False,
        )
        if item is None:
            log.warning(
                "classified 跳过 %s（不在 classifying，可能已被并发删除或转入下载）", hash_key
            )
            return None
        await self._bus.emit(
            Event(
                EventType.CLASSIFY_DONE,
                {
                    "hash": hash_key,
                    "category": category,
                    "status": item.status.value,
                    "confidence": result.get("confidence", ""),
                    "reason": result.get("reason", ""),
                    "updated_at": item.updated_at.isoformat(),
                },
            )
        )
        await self._emit_item_changed(item)
        return item

    async def failed(self, hash_key: str, error_msg: str):
        """分类失败时回退状态到 pending，以便后续重试。"""
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.classifying},
            status=TaskStatus.pending,
            error_msg=error_msg,
        )
        if item is None:
            return
        await self._emit_item_changed(item)

    async def manually_classified(self, hash_key: str, category: str) -> bool:
        """手动分类：原子状态守卫 + 同步更新 save_path + 锁定 category_locked 防止下载时被覆写。"""
        safe_segment = _safe_fs_segment(category)
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.pending, TaskStatus.error},
            category=category,
            save_path=safe_segment,
            category_locked=True,
        )
        if item is None:
            return False
        await self._bus.emit(
            Event(
                EventType.CLASSIFY_DONE,
                {
                    "hash": hash_key,
                    "category": category,
                    "status": item.status.value,
                    "confidence": "manual",
                    "reason": "手动修改",
                    "updated_at": item.updated_at.isoformat(),
                },
            )
        )
        await self._emit_item_changed(item)
        return True


class DownloadTransitions(_TransitionBase):
    """下载域：下载生命周期相关的状态转换。"""

    RECOVER_LIMIT = 1000
    INTERRUPTED_ADDING_MSG = (
        "上次提交到下载中心时服务被中断，结果未知；已取得任务编号的记录会自动同步。"
        "若仍未恢复，请先在 NAS 下载中心核对，避免重复提交。"
    )

    def __init__(self, store: ItemStore, bus: MessageBus):
        super().__init__(store, bus)
        self._submit_lock = asyncio.Lock()

    async def recover_interrupted(self) -> int:
        """服务启动时回收进程异常中断导致的僵尸态：

        - ``adding`` → ``TaskStatus.error``（``torrent_state="submit_interrupted"``，
          严守防重复下载铁律，由同步循环核对或用户核实后再试）；
        - ``classifying`` → ``TaskStatus.pending``（本地纯计算无外部副作用，直接退回待处理）。
        """
        recovered = 0

        # 1. 回收中断的 adding → error（防重复提交）
        try:
            adding_items = await self._store.list(
                status=TaskStatus.adding.value, limit=self.RECOVER_LIMIT
            )
        except Exception:
            log.exception("读取「加入中」条目失败，跳过 adding 恢复")
            adding_items = []

        adding_recovered = 0
        for item in adding_items:
            updated = await self._store.update_if_status(
                item.hash,
                {TaskStatus.adding},
                status=TaskStatus.error,
                error_msg=self.INTERRUPTED_ADDING_MSG,
                torrent_state="submit_interrupted",
            )
            if updated is None:
                continue
            adding_recovered += 1
            recovered += 1
            await self._emit_item_changed(updated)
        if adding_recovered:
            log.warning(
                "上次运行有 %d 条「加入 qB」被中断，已退回可重试状态（%s）",
                adding_recovered,
                self.INTERRUPTED_ADDING_MSG,
            )
        if len(adding_items) >= self.RECOVER_LIMIT:
            log.warning(
                "「加入中」条目达到回收上限 %d 条，其余留给 qB 同步处理",
                self.RECOVER_LIMIT,
            )

        # 2. 回收中断的 classifying → pending（消除永久僵尸态）
        try:
            classifying_items = await self._store.list(
                status=TaskStatus.classifying.value, limit=self.RECOVER_LIMIT
            )
        except Exception:
            log.exception("读取「分类中」条目失败，跳过 classifying 恢复")
            classifying_items = []

        classifying_recovered = 0
        for item in classifying_items:
            updated = await self._store.update_if_status(
                item.hash,
                {TaskStatus.classifying},
                status=TaskStatus.pending,
                error_msg=None,
            )
            if updated is None:
                continue
            classifying_recovered += 1
            recovered += 1
            await self._emit_item_changed(updated)
        if classifying_recovered:
            log.warning(
                "上次运行有 %d 条「分类中」被中断，已恢复为待处理（pending）",
                classifying_recovered,
            )

        return recovered

    async def submitting(self, hash_key: str) -> bool:
        async with self._submit_lock:
            item = await self._store.get(hash_key)
            if item is None:
                return False
            updated = await self._store.update_if_status(
                hash_key,
                {TaskStatus.pending, TaskStatus.error},
                status=TaskStatus.adding,
                progress=0.0,
                torrent_state="submitting",
                error_msg=None,
            )
            if updated is None:
                return False
        await self._emit_item_changed(updated)
        await self._bus.emit(Event(EventType.DOWNLOAD_START, {"hash": hash_key, "name": item.name}))
        return True

    async def submitted(self, hash_key: str):
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.adding},
            status=TaskStatus.queued,
            torrent_state="submitted",
            progress=0.0,
            error_msg=None,
        )
        if item is None:
            return
        await self._emit_item_changed(item)
        await self._emit_download_result(item, previous_status=TaskStatus.adding)

    async def failed(
        self,
        hash_key: str,
        error_msg: str,
        *,
        expected_statuses: set[TaskStatus] | frozenset[TaskStatus] = _FAILABLE_STATUSES,
    ):
        item = await self._store.update_if_status(
            hash_key,
            expected_statuses,
            status=TaskStatus.error,
            error_msg=error_msg,
        )
        if item is None:
            return
        try:
            await self._emit_item_changed(item)
        except Exception:
            log.exception("download failure STORE_CHANGED 发送失败 hash=%s", hash_key)
        try:
            await self._emit_download_result(item)
        except Exception:
            log.exception("download failure DOWNLOAD_RESULT 发送失败 hash=%s", hash_key)

    async def removed(
        self,
        hash_key: str,
        previous_status: TaskStatus | None,
        *,
        expected_version: int | None = None,
    ) -> bool:
        """任务已从下载器中移除；返回 True 表示写入成功。"""
        kwargs: dict = {}
        if expected_version is not None:
            kwargs["expected_version"] = expected_version
        item = await self._store.update_if_status(
            hash_key,
            _REMOVABLE_STATUSES,
            status=TaskStatus.error,
            error_msg="任务已从下载器中移除",
            torrent_state="removed",
            **kwargs,
        )
        if item is None:
            return False
        await self.state_changed(item, previous_status)
        return True

    async def status_changed(
        self,
        hash_key: str,
        *,
        fields: dict,
        previous_status: TaskStatus | None,
        expected_version: int | None = None,
    ) -> bool:
        """同步 qB 状态：支持乐观锁版本 CAS 更新，返回是否成功落盘。"""
        if not fields:
            return False
        kwargs = dict(fields)
        if expected_version is not None:
            kwargs["expected_version"] = expected_version
        item = await self._store.update(hash_key, **kwargs)
        if item is None:
            return False
        await self.state_changed(item, previous_status)
        return True

    async def state_changed(
        self,
        item: MagnetItem,
        previous_status: TaskStatus | None = None,
    ):
        await self._emit_item_changed(item)
        await self._emit_download_result(item, previous_status)

    @staticmethod
    def _compute_snapshot_diff(item: MagnetItem, mapped: dict) -> dict:
        fields: dict = {}
        if mapped["status"] is None:
            if item.progress != mapped["progress"]:
                fields["progress"] = mapped["progress"]
            return fields

        if item.status != mapped["status"]:
            fields["status"] = mapped["status"]
        if item.progress != mapped["progress"]:
            fields["progress"] = mapped["progress"]
        if item.torrent_state != mapped["torrent_state"]:
            fields["torrent_state"] = mapped["torrent_state"]
        mapped_error = mapped.get("error_msg")
        if mapped["status"] == TaskStatus.error and mapped_error:
            if item.error_msg != mapped_error:
                fields["error_msg"] = mapped_error
        elif item.error_msg and mapped["status"] != TaskStatus.error:
            fields["error_msg"] = None
        return fields

    async def reconcile_snapshot(
        self,
        hash_key: str,
        item: MagnetItem,
        torrent: dict | None,
        *,
        was_removed: bool = False,
    ) -> bool:
        """乐观锁有界重试（最多 3 次）对账下载状态；持续冲突抛 OptimisticLockConflict 防止丢终态。"""
        current: MagnetItem | None = item

        if torrent is None:
            if not was_removed:
                return False
            for attempt in range(_MAX_CAS_RETRIES):
                if current is None or current.status == TaskStatus.success:
                    return False
                ok = await self.removed(
                    hash_key,
                    current.status,
                    expected_version=current.version,
                )
                if ok:
                    return True
                current = await self._store.get(hash_key)
                if current is None or current.status == TaskStatus.success:
                    return False
                if attempt + 1 >= _MAX_CAS_RETRIES:
                    raise OptimisticLockConflict(
                        f"reconcile_snapshot removed CAS 冲突超过 {_MAX_CAS_RETRIES} 次 hash={hash_key}"
                    )
            return False

        try:
            mapped = (
                torrent["download_state"]
                if "download_state" in torrent
                else TorrentStatusMapper.map(torrent)
            )
        except Exception:
            log.warning("无法映射 torrent 状态，跳过 hash=%s", hash_key, exc_info=True)
            return False

        for attempt in range(_MAX_CAS_RETRIES):
            if current is None:
                return False
            fields = self._compute_snapshot_diff(current, mapped)
            if not fields:
                return False
            ok = await self.status_changed(
                hash_key,
                fields=fields,
                previous_status=current.status,
                expected_version=current.version,
            )
            if ok:
                return True
            current = await self._store.get(hash_key)
            if current is None:
                return False
            if attempt + 1 >= _MAX_CAS_RETRIES:
                raise OptimisticLockConflict(
                    f"reconcile_snapshot update CAS 冲突超过 {_MAX_CAS_RETRIES} 次 hash={hash_key}"
                )
        return False
