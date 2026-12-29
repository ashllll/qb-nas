"""
Application context — dependency container for Magnet Harvester.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from fastapi import Request

from magnet_harvester.config import Aria2Config, Settings, settings as default_settings

if TYPE_CHECKING:
    from magnet_harvester.api.websocket import WSBroadcaster
    from magnet_harvester.aria2_client import Aria2BridgeClient
    from magnet_harvester.bus import MessageBus
    from magnet_harvester.classifier import LocalClassifier
    from magnet_harvester.crawler import MagnetCrawler
    from magnet_harvester.db import SQLiteDatabase
    from magnet_harvester.errors import ErrorHandler
    from magnet_harvester.pipeline import HarvestPipeline
    from magnet_harvester.services.ingest import IngestService
    from magnet_harvester.services.item_queries import ItemQueryExecutor
    from magnet_harvester.services.observability import ObservabilitySnapshot
    from magnet_harvester.services.probe import CachedProbe
    from magnet_harvester.services.qbit_sync import QBitSyncLoop
    from magnet_harvester.services.stats import SystemStats
    from magnet_harvester.services.trackers import TrackerService
    from magnet_harvester.services.user_actions import UserActionExecutor
    from magnet_harvester.store import ItemStore
    from magnet_harvester.utils.bg_tasks import BGTaskManager

log = logging.getLogger(__name__)


@dataclass
class CoreServices:
    """基础设施层：所有服务的公共依赖。"""

    store: ItemStore
    bus: MessageBus
    pipeline: HarvestPipeline
    crawler: MagnetCrawler
    classifier: LocalClassifier
    qbit: Aria2BridgeClient


@dataclass
class AppServices:
    """用户面向层：路由和 WebSocket 使用的服务。"""

    action_executor: UserActionExecutor | None = None
    observability: ObservabilitySnapshot | None = None
    item_queries: ItemQueryExecutor | None = None
    ingest: IngestService | None = None
    broadcaster: WSBroadcaster | None = None
    trackers: TrackerService | None = None


@dataclass
class RuntimeState:
    """运行时协调层：生命周期、热替换、错误处理与共享数据库连接。"""

    api_key: str = ""
    stats: SystemStats | None = None
    bg_manager: BGTaskManager | None = None
    error_handler: ErrorHandler | None = None
    qbit_sync: QBitSyncLoop | None = None
    qbit_runtime: QBitRuntime | None = None
    db: SQLiteDatabase | None = None
    qbit_probe: CachedProbe | None = None


@dataclass
class AppContext:
    """Root holding the core, application, and runtime containers."""

    core: CoreServices
    app_services: AppServices = field(default_factory=AppServices)
    runtime: RuntimeState = field(default_factory=RuntimeState)

    def replacement_target(self) -> QBitReplacementTarget:
        """提取下载器热替换所需的最窄依赖集合。"""
        return QBitReplacementTarget(
            qbit=self.core.qbit,
            pipeline=self.core.pipeline,
            qbit_sync=self.runtime.qbit_sync,
            observability=self.app_services.observability,
            qbit_probe=self.runtime.qbit_probe,
            on_qbit_replaced=lambda new_qbit: setattr(self.core, "qbit", new_qbit),
        )


@dataclass
class QBitReplacementTarget:
    """热替换下载器客户端所需的最窄依赖集合。"""

    qbit: Aria2BridgeClient | None = None
    pipeline: HarvestPipeline | None = None
    qbit_sync: QBitSyncLoop | None = None
    observability: ObservabilitySnapshot | None = None
    qbit_probe: CachedProbe | None = None
    on_qbit_replaced: Callable[[Aria2BridgeClient], None] | None = None


@dataclass
class QBitRuntime:
    """下载器配置热替换适配器 — 只依赖 QBitReplacementTarget。"""

    target: QBitReplacementTarget
    client_factory: Callable[..., Aria2BridgeClient]
    settings: Settings = field(default_factory=lambda: default_settings)
    transaction_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @classmethod
    def from_context(cls, ctx: AppContext, **kwargs) -> QBitRuntime:
        return cls(target=ctx.replacement_target(), **kwargs)

    async def replace_aria2_config(
        self,
        rpc_url: str | None,
        secret: str | None,
        save_path: str | None,
    ) -> dict:
        async with self.transaction_lock:
            candidate = self.settings.build_aria2_config(
                rpc_url=rpc_url, secret=secret, save_path=save_path
            )
            return await self._replace_config(
                candidate, self.settings.persist_aria2_config, self.settings.commit_aria2_config
            )

    async def _replace_config(
        self,
        candidate: Aria2Config,
        persist: Callable,
        commit: Callable,
    ) -> dict:
        old_qbit = self.target.qbit
        old_config = getattr(old_qbit, "config", None)
        new_qbit = self.client_factory(config=candidate)
        try:
            connected = await asyncio.wait_for(new_qbit.ping(), timeout=5.0)
        except asyncio.TimeoutError:
            await new_qbit.close()
            return {"status": "failed", "connected": False}
        except (Exception, asyncio.CancelledError):
            await new_qbit.close()
            raise
        if not connected:
            await new_qbit.close()
            return {"status": "failed", "connected": False}

        try:
            await asyncio.to_thread(persist, candidate)
        except (OSError, asyncio.CancelledError):
            await new_qbit.close()
            raise

        try:
            await self._replace_runtime(new_qbit)
            if self.target.qbit is not new_qbit:
                raise RuntimeError("热替换下载器客户端失败")
        except (Exception, asyncio.CancelledError) as exc:
            await new_qbit.close()
            if old_config is not None:
                try:
                    await asyncio.to_thread(persist, old_config)
                    commit(old_config)
                except OSError:
                    log.exception("热替换失败后回滚下载器配置持久化失败")
            if isinstance(exc, (RuntimeError, asyncio.CancelledError)):
                raise
            raise RuntimeError("热替换下载器客户端失败") from exc

        commit(candidate)
        if self.target.qbit_probe is not None:
            invalidate = getattr(self.target.qbit_probe, "invalidate", None)
            if callable(invalidate):
                invalidate()
        await self._close_replaced_client(old_qbit, new_qbit)
        return {"status": "ok", "connected": True}

    async def _replace_runtime(self, new_qbit: Aria2BridgeClient) -> None:
        old_qbit = self.target.qbit
        try:
            await asyncio.wait_for(self._commit_runtime(new_qbit), timeout=30.0)
        except asyncio.TimeoutError:
            await self._rollback_runtime(old_qbit)
            raise RuntimeError("热替换下载器客户端超时") from None
        except (asyncio.CancelledError, Exception):
            await self._rollback_runtime(old_qbit)
            raise

    async def _close_replaced_client(
        self, old_qbit: Aria2BridgeClient | None, new_qbit: Aria2BridgeClient
    ) -> None:
        if old_qbit is not None and old_qbit is not new_qbit:
            try:
                await asyncio.wait_for(old_qbit.close(), timeout=15.0)
            except asyncio.TimeoutError:
                log.error("关闭旧下载器客户端超时")
            except Exception:
                log.exception("关闭旧下载器客户端失败")

    async def _commit_runtime(self, new_qbit: Aria2BridgeClient) -> None:
        if self.target.pipeline is not None:
            self.target.pipeline.replace_download_phase(new_qbit)
        if self.target.qbit_sync is not None:
            await self.target.qbit_sync.replace_qbit_client(new_qbit)
        if self.target.observability is not None:
            self.target.observability.replace_qbit_client(new_qbit)
        self.target.qbit = new_qbit
        if self.target.on_qbit_replaced is not None:
            self.target.on_qbit_replaced(new_qbit)

    async def _rollback_runtime(self, old_qbit: Aria2BridgeClient | None) -> None:
        if old_qbit is None:
            return
        if self.target.pipeline is not None:
            try:
                self.target.pipeline.replace_download_phase(old_qbit)
            except Exception:
                log.exception("回滚 pipeline 下载器客户端失败")
        if self.target.qbit_sync is not None:
            try:
                await self.target.qbit_sync.replace_qbit_client(old_qbit)
            except Exception:
                log.exception("回滚下载器同步客户端失败")
        if self.target.observability is not None:
            try:
                self.target.observability.replace_qbit_client(old_qbit)
            except Exception:
                log.exception("回滚可观测下载器客户端失败")
        self.target.qbit = old_qbit
        if self.target.on_qbit_replaced is not None:
            self.target.on_qbit_replaced(old_qbit)


def get_context(request: Request) -> AppContext:
    return request.app.state.ctx
