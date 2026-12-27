"""User-facing runtime status and stats snapshots."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from magnet_harvester.config import settings
from magnet_harvester.models import TaskStatus
from magnet_harvester.services.probe import CachedProbe
from magnet_harvester.store import ItemStore

if TYPE_CHECKING:
    from magnet_harvester.api.websocket import WSBroadcaster
    from magnet_harvester.aria2_client import Aria2BridgeClient
    from magnet_harvester.classifier import LocalClassifier
    from magnet_harvester.errors import ErrorHandler
    from magnet_harvester.services.stats import SystemStats

_DISK_CACHE_TTL = 15.0


class ObservabilitySnapshot:
    """Builds API-facing runtime snapshots behind one interface."""

    def __init__(
        self,
        *,
        store: ItemStore,
        qbit: Aria2BridgeClient,
        stats: SystemStats | None = None,
        broadcaster: WSBroadcaster | None = None,
        error_handler: ErrorHandler | None = None,
        classifier: LocalClassifier | None = None,
        probe: CachedProbe | None = None,
    ):
        self._store = store
        self._qbit = qbit
        self._stats = stats
        self._broadcaster = broadcaster
        self._error_handler = error_handler
        self._classifier = classifier
        self._probe = probe or CachedProbe(ttl=10.0, timeout=1.5)
        self._disk_cache: tuple[dict, float, str] | None = None

    def replace_qbit_client(self, new_qbit: Aria2BridgeClient) -> None:
        self._qbit = new_qbit
        self._probe.invalidate()

    async def _disk_space(self) -> dict:
        now = time.monotonic()
        base_path = str(getattr(settings, "FS_BASE_PATH", "") or "")
        cached = self._disk_cache
        if cached is not None and cached[1] > now and cached[2] == base_path:
            return cached[0]
        data = await asyncio.to_thread(settings.check_disk_space)
        self._disk_cache = (data, now + _DISK_CACHE_TTL, base_path)
        return data

    async def system_status(self) -> dict:
        qbit_ok = await self._probe.read(self._qbit.ping)
        store_stats = await self._store.stats()
        by_status = store_stats.by_status
        tracked = sum(
            by_status.get(status.value, 0)
            for status in (TaskStatus.adding, TaskStatus.queued, TaskStatus.downloading)
        )
        return {
            "qbittorrent": "online" if qbit_ok else "offline",
            "classifier": "local_rules",
            "items_count": store_stats.total,
            "tracked_downloads": tracked,
            "qbit_stats": self._qbit.get_stats(),
            "disk_space": await self._disk_space(),
        }

    async def health(self) -> dict:
        qbit_ok = await self._probe.read(self._qbit.ping)
        classifier_ok = False
        if self._classifier is not None:
            try:
                self._classifier.get_cache_stats()
                classifier_ok = True
            except Exception:
                classifier_ok = False
        return {
            "healthy": qbit_ok and classifier_ok,
            "qbittorrent": qbit_ok,
            "classifier": classifier_ok,
        }

    async def api_stats(self) -> dict:
        if self._stats is not None:
            self._stats.record_api_call()
            result = self._stats.as_dict()
        else:
            result = {"api_calls": 0}
        result["active_items"] = await self._store.count()
        result["websocket_clients"] = (
            self._broadcaster.active_count if self._broadcaster is not None else 0
        )
        if self._error_handler is not None:
            result["error_stats"] = self._error_handler.get_error_stats()
        return result
