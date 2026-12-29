"""
Magnet item lifecycle modules apply state changes and publish events.

Organized into three deep modules: Discovery, Classification, and Download.
All concurrent state mutations use atomic status guards and optimistic locking
(CAS version with bounded retries) to prevent lost updates and zombie states.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from magnet_harvester.bus import Event, EventType, MessageBus
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.qbit_client.paths import _safe_fs_segment
from magnet_harvester.store import ItemStore
from magnet_harvester.utils.serializers import item_payload
from magnet_harvester.utils.timeutil import utc_now

log = logging.getLogger(__name__)

_FAILABLE_STATUSES = frozenset(TaskStatus) - {
    TaskStatus.success,
    TaskStatus.error,
    TaskStatus.skipped,
}
_REMOVABLE_STATUSES = frozenset(TaskStatus) - {TaskStatus.success, TaskStatus.adding}
_MAX_CAS_RETRIES = 3
# 超过此批量阈值改为单帧 ITEMS_BATCH_CHANGED，避免 500 条批量分类打爆客户端 WS 有界队列。
_BATCH_EVENT_THRESHOLD = 10

_LEGACY_TORRENT_STATE_MAP: dict[str, TaskStatus] = {
    "downloading": TaskStatus.downloading,
    "forceddl": TaskStatus.downloading,
    "stalleddl": TaskStatus.downloading,
    "metadl": TaskStatus.downloading,
    "allocating": TaskStatus.downloading,
    "checkingdl": TaskStatus.downloading,
    "queueddl": TaskStatus.queued,
    "checkingresumedata": TaskStatus.queued,
    "pauseddl": TaskStatus.paused,
    "stoppeddl": TaskStatus.paused,
    "uploading": TaskStatus.success,
    "completed": TaskStatus.success,
    "forcedup": TaskStatus.success,
    "stalledup": TaskStatus.success,
    "queuedup": TaskStatus.success,
    "pausedup": TaskStatus.success,
    "stoppedup": TaskStatus.success,
    "checkingup": TaskStatus.success,
    "error": TaskStatus.error,
    "missingfiles": TaskStatus.error,
}


def _map_torrent_state(torrent: dict) -> dict:
    """优先读取 Aria2 提供的 download_state，兜底兼容测试夹具里的旧状态字典。"""
    if "download_state" in torrent:
        return torrent["download_state"]
    raw_state = str(torrent.get("state") or "")
    raw_prog = float(torrent.get("progress") or 0.0)
    progress = round(raw_prog * 100.0 if raw_prog <= 1.0 else raw_prog, 1)
    mapped = _LEGACY_TORRENT_STATE_MAP.get(raw_state.lower())
    error_msg = torrent.get("error_msg")
    if mapped == TaskStatus.error and not error_msg:
        error_msg = f"qB 种子状态异常: {raw_state}"
    return {
        "status": mapped,
        "progress": min(100.0, max(0.0, progress)),
        "torrent_state": raw_state,
        "error_msg": error_msg,
    }


class OptimisticLockConflict(RuntimeError):
    """乐观锁 CAS 在有界重试后仍冲突：本轮未提交，不许提前消费 removed_hashes。"""


class _TransitionBase:
    """域对象基类：封装 store/bus 依赖和事件发射辅助方法。"""

    def __init__(self, store: ItemStore, bus: MessageBus):
        self._store = store
        self._bus = bus

    async def _emit_item_changed(self, item: MagnetItem | None) -> None:
        if item is not None:
            await self._bus.emit(Event(EventType.STORE_CHANGED, {"item": item_payload(item)}))

    async def _emit_batch_changed(self, items: Sequence[MagnetItem], *, kind: str) -> None:
        if not items:
            return
        if len(items) <= _BATCH_EVENT_THRESHOLD:
            for item in items:
                await self._emit_item_changed(item)
            return
        await self._bus.emit(
            Event(
                EventType.ITEMS_BATCH_CHANGED,
                {"kind": kind, "items": [item_payload(item) for item in items]},
            )
        )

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
                        "version": item.version,
                        "updated_at": item.updated_at.isoformat(),
                    },
                )
            )


class DiscoveryTransitions(_TransitionBase):
    """发现域：磁力链接发现相关的状态转换。"""

    async def found(self, item: MagnetItem) -> bool:
        if not await self._store.add(item):
            return False
        try:
            await self._bus.emit(Event(EventType.MAGNET_FOUND, {"item": item_payload(item)}))
        except Exception:
            log.warning("MAGNET_FOUND emit 失败，item 已持久化 hash=%s", item.hash, exc_info=True)
        return True

    async def found_many(self, items: Sequence[MagnetItem]) -> list[MagnetItem]:
        """单事务批量入库，大批量时合并为单帧事件防 WS 断连风暴。"""
        added = await self._store.add_many(items)
        if not added:
            return []
        try:
            if len(added) <= _BATCH_EVENT_THRESHOLD:
                for item in added:
                    await self._bus.emit(
                        Event(EventType.MAGNET_FOUND, {"item": item_payload(item)})
                    )
            else:
                await self._emit_batch_changed(added, kind="magnet_found")
        except Exception:
            log.warning("批量发现事件 emit 失败，%d 条已持久化", len(added), exc_info=True)
        return added

    async def cleared(self) -> int:
        count = await self._store.clear()
        await self._bus.emit(Event(EventType.ITEMS_CLEARED, {"count": count}))
        remaining = await self._store.count()
        if remaining > 0:
            log.warning("cleared() 后 store 仍有 %d 个条目（并发写入）", remaining)
            try:
                survivors = await self._store.list(limit=min(max(remaining, 500), 5000))
                if survivors:
                    await self._bus.emit(
                        Event(
                            EventType.ITEMS_BATCH_CHANGED,
                            {
                                "kind": "magnet_found",
                                "items": [item_payload(item) for item in survivors],
                            },
                        )
                    )
            except Exception:
                log.warning("cleared() 后补发并发幸存条目事件失败", exc_info=True)
        return count

    async def removed(self, hash_key: str) -> bool:
        if not await self._store.remove(hash_key):
            return False
        try:
            await self._bus.emit(
                Event(
                    EventType.ITEM_REMOVED,
                    {"hash": hash_key, "removed_at": utc_now().isoformat()},
                )
            )
        except Exception:
            log.warning("ITEM_REMOVED emit 失败，item 已删除 hash=%s", hash_key, exc_info=True)
        return True


class ClassificationTransitions(_TransitionBase):
    """分类域：分类生命周期相关的状态转换（含单事务批量迁移）。"""

    def __init__(self, store: ItemStore, bus: MessageBus):
        super().__init__(store, bus)
        self._prior_error_snapshots: dict[str, tuple[float, str | None, str | None]] = {}

    async def started(self, hash_key: str) -> bool:
        prior = await self._store.get(hash_key)
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.pending, TaskStatus.error},
            status=TaskStatus.classifying,
            error_msg=None,
        )
        if item is None:
            return False
        if prior is not None and prior.status == TaskStatus.error:
            self._prior_error_snapshots[hash_key] = (
                prior.progress,
                prior.torrent_state,
                prior.error_msg,
            )
        else:
            self._prior_error_snapshots.pop(hash_key, None)
        await self._emit_item_changed(item)
        return True

    async def started_many(
        self, hashes: Sequence[str], *, exclude_category_locked: bool = False
    ) -> list[MagnetItem]:
        """单事务批量进入 classifying，记录原 error 状态快照以便重分类后保留。"""
        existing = await self._store.get_many(hashes) if hashes else {}
        try:
            updated = await self._store.update_if_status_many(
                hashes,
                {TaskStatus.pending, TaskStatus.error},
                exclude_category_locked=exclude_category_locked,
                status=TaskStatus.classifying,
                error_msg=None,
            )
        except TypeError:
            # 兼容未实现 exclude_category_locked 的极简测试桩
            filtered = (
                [
                    h
                    for h in hashes
                    if not ((it := existing.get(h)) is not None and it.category_locked)
                ]
                if exclude_category_locked
                else hashes
            )
            updated = await self._store.update_if_status_many(
                filtered,
                {TaskStatus.pending, TaskStatus.error},
                status=TaskStatus.classifying,
                error_msg=None,
            )
        for item in updated:
            prior = existing.get(item.hash)
            if prior is not None and prior.status == TaskStatus.error:
                self._prior_error_snapshots[item.hash] = (
                    prior.progress,
                    prior.torrent_state,
                    prior.error_msg,
                )
            else:
                self._prior_error_snapshots.pop(item.hash, None)
        await self._emit_batch_changed(updated, kind="classify_start")
        return updated

    async def classified(self, hash_key: str, result: dict) -> MagnetItem | None:
        raw_cat = result.get("category")
        category = raw_cat.strip() if isinstance(raw_cat, str) and raw_cat.strip() else "其他"
        prior_err = self._prior_error_snapshots.get(hash_key)
        if prior_err is not None:
            status_fields: dict = {
                "status": TaskStatus.error,
                "progress": prior_err[0],
                "torrent_state": prior_err[1],
                "error_msg": prior_err[2],
            }
        else:
            status_fields = {
                "status": TaskStatus.pending,
                "progress": 0.0,
                "torrent_state": None,
                "error_msg": None,
            }
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.classifying},
            category=category,
            save_path=result.get("save_path", ""),
            category_locked=False,
            **status_fields,
        )
        self._prior_error_snapshots.pop(hash_key, None)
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
                    "version": item.version,
                    "updated_at": item.updated_at.isoformat(),
                },
            )
        )
        await self._emit_item_changed(item)
        return item

    async def classified_many(self, pairs: Sequence[tuple[str, dict]]) -> list[MagnetItem]:
        """单事务批量落盘分类结果，大批量合并为单帧 WS 推送。"""
        if not pairs:
            return []
        seen_hashes: set[str] = set()
        result_by_hash: dict[str, dict] = {}
        updates: list[tuple[str, dict]] = []
        for hash_key, res in pairs:
            if hash_key in seen_hashes:
                continue
            seen_hashes.add(hash_key)
            result_by_hash[hash_key] = res
            raw_cat = res.get("category")
            category = raw_cat.strip() if isinstance(raw_cat, str) and raw_cat.strip() else "其他"
            prior_err = self._prior_error_snapshots.get(hash_key)
            if prior_err is not None:
                status_fields: dict = {
                    "status": TaskStatus.error,
                    "progress": prior_err[0],
                    "torrent_state": prior_err[1],
                    "error_msg": prior_err[2],
                }
            else:
                status_fields = {
                    "status": TaskStatus.pending,
                    "progress": 0.0,
                    "torrent_state": None,
                    "error_msg": None,
                }
            updates.append(
                (
                    hash_key,
                    {
                        "category": category,
                        "save_path": res.get("save_path") or "",
                        "category_locked": False,
                        **status_fields,
                    },
                )
            )
        updated = await self._store.update_many(updates, expected_statuses={TaskStatus.classifying})
        for h in seen_hashes:
            self._prior_error_snapshots.pop(h, None)
        if len(updated) <= _BATCH_EVENT_THRESHOLD:
            for item in updated:
                res = result_by_hash.get(item.hash, {})
                await self._bus.emit(
                    Event(
                        EventType.CLASSIFY_DONE,
                        {
                            "hash": item.hash,
                            "category": item.category or "其他",
                            "status": item.status.value,
                            "confidence": res.get("confidence", ""),
                            "reason": res.get("reason", ""),
                            "version": item.version,
                            "updated_at": item.updated_at.isoformat(),
                        },
                    )
                )
                await self._emit_item_changed(item)
        else:
            await self._emit_batch_changed(updated, kind="classify_done")
        return updated

    async def failed(self, hash_key: str, error_msg: str):
        self._prior_error_snapshots.pop(hash_key, None)
        item = await self._store.update_if_status(
            hash_key,
            {TaskStatus.classifying},
            status=TaskStatus.pending,
            error_msg=error_msg,
        )
        if item is not None:
            await self._emit_item_changed(item)

    async def failed_many(self, hashes: Sequence[str], error_msg: str) -> list[MagnetItem]:
        if any(h in self._prior_error_snapshots for h in hashes):
            updates: list[tuple[str, dict]] = []
            for h in dict.fromkeys(hashes):
                prior_err = self._prior_error_snapshots.pop(h, None)
                if prior_err is not None:
                    updates.append(
                        (
                            h,
                            {
                                "status": TaskStatus.error,
                                "progress": prior_err[0],
                                "torrent_state": prior_err[1],
                                "error_msg": prior_err[2] or error_msg,
                            },
                        )
                    )
                else:
                    updates.append((h, {"status": TaskStatus.pending, "error_msg": error_msg}))
            updated = await self._store.update_many(
                updates, expected_statuses={TaskStatus.classifying}
            )
        else:
            updated = await self._store.update_if_status_many(
                hashes,
                {TaskStatus.classifying},
                status=TaskStatus.pending,
                error_msg=error_msg,
            )
        await self._emit_batch_changed(updated, kind="classify_failed")
        return updated

    async def manually_classified(self, hash_key: str, category: str) -> bool:
        """手动分类：原子状态守卫 + 同步更新 save_path + 锁定 category_locked。"""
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
                    "version": item.version,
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

    async def _recover_status(
        self,
        source_status: TaskStatus,
        *,
        label: str,
        fields: dict,
    ) -> int:
        try:
            items = await self._store.list(status=source_status.value, limit=self.RECOVER_LIMIT)
        except Exception:
            log.exception("读取「%s」条目失败，跳过 %s 恢复", label, source_status.value)
            return 0
        if not items:
            return 0
        updated = await self._store.update_if_status_many(
            [item.hash for item in items],
            {source_status},
            **fields,
        )
        await self._emit_batch_changed(updated, kind=f"recover_{source_status.value}")
        if updated:
            log.warning("上次运行有 %d 条「%s」被中断，已恢复", len(updated), label)
        if len(items) >= self.RECOVER_LIMIT:
            log.warning("「%s」条目达到回收上限 %d 条，其余留给同步处理", label, self.RECOVER_LIMIT)
        return len(updated)

    async def recover_interrupted(self) -> int:
        """启动时回收进程异常中断导致的 adding / classifying 僵尸态。"""
        adding_count = await self._recover_status(
            TaskStatus.adding,
            label="加入中",
            fields={
                "status": TaskStatus.error,
                "error_msg": self.INTERRUPTED_ADDING_MSG,
                "torrent_state": "submit_interrupted",
            },
        )
        classifying_count = await self._recover_status(
            TaskStatus.classifying,
            label="分类中",
            fields={"status": TaskStatus.pending, "error_msg": None},
        )
        return adding_count + classifying_count

    async def submitting(self, hash_key: str) -> bool:
        async with self._submit_lock:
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
        await self._bus.emit(
            Event(EventType.DOWNLOAD_START, {"hash": hash_key, "name": updated.name})
        )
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
        item = await self._store.update_if_status(
            hash_key,
            _REMOVABLE_STATUSES,
            expected_version=expected_version,
            status=TaskStatus.error,
            error_msg="任务已从下载器中移除",
            torrent_state="removed",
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
        if not fields:
            return False
        item = await self._store.update(hash_key, expected_version=expected_version, **fields)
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
        """乐观锁有界重试（最多 3 次）对账下载状态；持续冲突抛 OptimisticLockConflict。"""
        current: MagnetItem | None = item
        mapped: dict | None = None
        if torrent is None:
            if not was_removed:
                return False
        else:
            try:
                mapped = _map_torrent_state(torrent)
            except Exception:
                log.warning("无法映射 torrent 状态，跳过 hash=%s", hash_key, exc_info=True)
                return False

        for attempt in range(_MAX_CAS_RETRIES):
            if current is None:
                return False
            if mapped is None:
                if current.status not in _REMOVABLE_STATUSES or (
                    current.status == TaskStatus.error
                    and current.torrent_state == "removed"
                    and current.error_msg == "任务已从下载器中移除"
                ):
                    return False
                ok = await self.removed(hash_key, current.status, expected_version=current.version)
            else:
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
            if current is None or (
                mapped is None
                and (
                    current.status not in _REMOVABLE_STATUSES
                    or (
                        current.status == TaskStatus.error
                        and current.torrent_state == "removed"
                        and current.error_msg == "任务已从下载器中移除"
                    )
                )
            ):
                return False
            if attempt + 1 >= _MAX_CAS_RETRIES:
                op = "removed" if mapped is None else "update"
                raise OptimisticLockConflict(
                    f"reconcile_snapshot {op} CAS 冲突超过 {_MAX_CAS_RETRIES} 次 hash={hash_key}"
                )
        return False
