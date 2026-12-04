"""Application runtime assembly helpers.

Splits build_runtime() into focused sub-functions so individual pieces
can be overridden in tests or extended without touching the full wiring.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from magnet_harvester.services.trackers import TrackerService

from magnet_harvester.api.websocket import WSBroadcaster
from magnet_harvester.bus import MessageBus
from magnet_harvester.classifier import LocalClassifier
from magnet_harvester.config import settings
from magnet_harvester.context.app_context import (
    AppContext,
    AppServices,
    CoreServices,
    QBitRuntime,
    RuntimeState,
)
from magnet_harvester.crawler import MagnetCrawler
from magnet_harvester.errors import ErrorHandler
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.aria2_client import Aria2BridgeClient
from magnet_harvester.jobs import JobStore
from magnet_harvester.services.ingest import IngestService
from magnet_harvester.services.item_queries import ItemQueryExecutor
from magnet_harvester.services.observability import ObservabilitySnapshot
from magnet_harvester.services.qbit_sync import QBitSyncLoop
from magnet_harvester.services.site_auth import SiteAuth
from magnet_harvester.services.stats import SystemStats
from magnet_harvester.services.user_actions import UserActionExecutor
from magnet_harvester.store import AsyncItemStore, InMemoryItemStore, SQLiteItemStore
from magnet_harvester.utils.bg_tasks import BGTaskManager

log = logging.getLogger(__name__)


@dataclass
class AppRuntime:
    ctx: AppContext
    sync_loop: QBitSyncLoop

    async def start(self):
        trackers = self.ctx.app_services.trackers
        if trackers is not None:
            await trackers.load()
            trackers.start(self.ctx.runtime.bg_manager)
        # 爬虫和同步循环独立启动，互不阻塞
        try:
            await self.ctx.core.crawler.start()
        except Exception as e:
            log.error("crawler 启动失败（降级模式，爬取功能不可用）: %s", e)

        # 上次进程在「加入 qB」的中途没了：那批条目停在 adding，界面没有任何重试入口。
        # 先退回可重试状态，再起同步循环（同步认得 error，qB 里真有的会长回去）。
        pipeline = self.ctx.core.pipeline
        if pipeline is not None and hasattr(pipeline, "recover_interrupted"):
            try:
                recovered = await pipeline.recover_interrupted()
                if recovered:
                    log.warning("回收 %d 条被中断的「加入 qB」记录", recovered)
            except Exception as e:
                log.error("回收被中断的「加入 qB」记录失败: %s", e)

        await self.sync_loop.start()
        # 上次没干完的抓取任务接着做（重启不丢活）
        ingest = self.ctx.app_services.ingest
        if ingest is not None:
            try:
                await ingest.resume_pending()
            except Exception as e:
                log.error("续跑未完成的抓取任务失败: %s", e)

    async def stop(self):
        try:
            await self.sync_loop.stop()
        except Exception as e:
            log.error("sync_loop 关闭失败: %s", e)

        # 抓取任务先退回 queued 并让出，任务管理器随后关闭
        if self.ctx.app_services.ingest is not None:
            try:
                await self.ctx.app_services.ingest.shutdown()
            except Exception as e:
                log.error("ingest 关闭失败: %s", e)

        if self.ctx.runtime.bg_manager is not None:
            try:
                await self.ctx.runtime.bg_manager.shutdown()
            except Exception as e:
                log.error("bg_manager 关闭失败: %s", e)

        # 广播器退订 MessageBus，断开强引用允许 GC 回收
        if self.ctx.app_services.broadcaster is not None:
            try:
                self.ctx.app_services.broadcaster.shutdown()
            except Exception as e:
                log.error("broadcaster 关闭失败: %s", e)

        try:
            await self.ctx.core.crawler.stop()
        except Exception as e:
            log.error("crawler 关闭失败: %s", e)

        try:
            await self.ctx.core.qbit.close()
        except Exception as e:
            log.error("qbit 关闭失败: %s", e)


# ── Sub-builders ────────────────────────────────


def _build_store():
    """Create the ItemStore backend based on configuration."""
    if settings.STORE_BACKEND == "sqlite":
        backend = SQLiteItemStore(db_path=settings.STORE_DB_PATH)
        log.info("使用 SQLite 持久化存储: %s", settings.STORE_DB_PATH)
    elif settings.STORE_BACKEND == "memory":
        backend = InMemoryItemStore()
        log.info("使用内存存储")
    else:
        # 配置层已经用 Literal 拦住非法值；这里再 fail-closed，防止运行时改坏配置后静默丢数据。
        raise ValueError(
            f"STORE_BACKEND={settings.STORE_BACKEND!r} 无效，只支持 'sqlite' 或 'memory'"
        )
    return AsyncItemStore(backend)


def _build_job_store() -> JobStore:
    """抓取任务与上报事件的持久化（和资源库共用同一个 SQLite 文件）。

    内存存储模式下任务也落 SQLite（默认路径），保证「重启后未完成的活能接着做」；
    测试/临时实例通过 STORE_DB_PATH 指到临时库。
    """
    return JobStore(db_path=settings.STORE_DB_PATH)


def _build_core():
    """Fundamental singletons: infrastructure layer components."""
    site_auth = SiteAuth.from_raw(settings.SITE_COOKIES)
    crawler = MagnetCrawler(config=settings.crawler, site_auth=site_auth)
    qbit = Aria2BridgeClient(config=settings.aria2)
    classifier = LocalClassifier()
    store = _build_store()
    bus = MessageBus()
    bg_manager = BGTaskManager()
    return site_auth, crawler, qbit, classifier, store, bus, bg_manager


def _build_data_layer(store, bus):
    """Data layer: transitions (state machine) and query executor."""
    discovery = DiscoveryTransitions(store=store, bus=bus)
    classification = ClassificationTransitions(store=store, bus=bus)
    downloads = DownloadTransitions(store=store, bus=bus)
    queries = ItemQueryExecutor(store=store)
    return discovery, classification, downloads, queries


def _build_pipeline(
    crawler, classifier, qbit, store, bus, bg_manager, discovery, classification, downloads
):
    """Core pipeline: orchestrates crawl → classify → download."""
    pipeline = HarvestPipeline(
        crawler=crawler,
        classifier=classifier,
        qbit=qbit,
        store=store,
        bus=bus,
        task_manager=bg_manager,
        discovery=discovery,
        classification=classification,
        downloads=downloads,
    )
    return pipeline


def _build_services(
    store,
    bus,
    pipeline,
    qbit,
    classifier,
    bg_manager,
    discovery,
    classification,
    downloads,
    stats,
    error_handler,
    crawler=None,
    jobs=None,
):
    """Application services: observability, actions, sync, ingest."""
    broadcaster = WSBroadcaster(bus=bus, store=store)
    observability = ObservabilitySnapshot(
        store=store,
        qbit=qbit,
        stats=stats,
        broadcaster=broadcaster,
        error_handler=error_handler,
        classifier=classifier,
    )
    action_executor = UserActionExecutor(
        store=store,
        pipeline=pipeline,
        task_manager=bg_manager,
        discovery=discovery,
        classification=classification,
        stats=stats,
    )
    sync_loop = QBitSyncLoop(
        qbit_client=qbit,
        store=store,
        bus=bus,
        task_manager=bg_manager,
        downloads=downloads,
        poll_interval=settings.ARIA2_SYNC_INTERVAL,
    )
    ingest = None
    if crawler is not None and jobs is not None:
        ingest = IngestService(
            store=store,
            jobs=jobs,
            classifier=classifier,
            crawler=crawler,
            bus=bus,
            discovery=discovery,
            classification=classification,
            task_manager=bg_manager,
            pipeline=pipeline,
            job_depth=settings.CRAWLER_MAX_DEPTH,
            job_concurrency=settings.INGEST_JOB_CONCURRENCY,
            max_attempts=settings.INGEST_JOB_MAX_ATTEMPTS,
        )
    return observability, action_executor, sync_loop, ingest, broadcaster


# ── Public API ──────────────────────────────────


def build_runtime() -> AppRuntime:
    """Build the full application runtime with all components wired.

    Uses modular sub-builders for readability and testability.
    """
    site_auth, crawler, qbit, classifier, store, bus, bg_manager = _build_core()
    trackers = TrackerService(
        Path(settings.STORE_DB_PATH).with_suffix(".trackers.json"),
        enabled=settings.TRACKER_AUTO_UPDATE,
    )
    qbit.trackers = trackers
    discovery, classification, downloads, queries = _build_data_layer(store, bus)
    error_handler = ErrorHandler()
    pipeline = _build_pipeline(
        crawler,
        classifier,
        qbit,
        store,
        bus,
        bg_manager,
        discovery,
        classification,
        downloads,
    )

    stats = SystemStats()
    jobs = _build_job_store()
    observability, action_executor, sync_loop, ingest, broadcaster = _build_services(
        store=store,
        bus=bus,
        pipeline=pipeline,
        qbit=qbit,
        classifier=classifier,
        bg_manager=bg_manager,
        discovery=discovery,
        classification=classification,
        downloads=downloads,
        stats=stats,
        error_handler=error_handler,
        crawler=crawler,
        jobs=jobs,
    )

    ctx = AppContext(
        core=CoreServices(
            store=store,
            bus=bus,
            pipeline=pipeline,
            crawler=crawler,
            classifier=classifier,
            qbit=qbit,
        ),
        app_services=AppServices(
            action_executor=action_executor,
            observability=observability,
            item_queries=queries,
            ingest=ingest,
            broadcaster=broadcaster,
            trackers=trackers,
        ),
        runtime=RuntimeState(
            api_key=settings.API_KEY,
            stats=stats,
            bg_manager=bg_manager,
            error_handler=error_handler,
            qbit_sync=sync_loop,
        ),
    )
    # QBitRuntime 只依赖从 AppContext 提取的 QBitReplacementTarget
    # （热替换所需的最窄依赖：qbit/pipeline/qbit_sync/observability），
    # 不再持有完整容器回引用。
    ctx.runtime.qbit_runtime = QBitRuntime.from_context(
        ctx,
        settings=settings,
        client_factory=partial(Aria2BridgeClient, trackers=trackers),
    )
    return AppRuntime(ctx=ctx, sync_loop=sync_loop)
