"""Application runtime assembly helpers.

Splits build_runtime() into focused sub-functions so individual pieces
can be overridden in tests or extended without touching the full wiring.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from magnet_harvester.services.trackers import TrackerService

from magnet_harvester.api.websocket import WSBroadcaster
from magnet_harvester.bus import MessageBus
from magnet_harvester.classifier import LocalClassifier
from magnet_harvester.config import read_secret, settings
from magnet_harvester.context.app_context import (
    AppContext,
    AppServices,
    CoreServices,
    QBitRuntime,
    RuntimeState,
)
from magnet_harvester.crawler import MagnetCrawler
from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.errors import ErrorHandler
from magnet_harvester.services.probe import CachedProbe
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
        eh = self.ctx.runtime.error_handler
        if isinstance(eh, logging.Handler):
            pkg_logger = logging.getLogger("magnet_harvester")
            if eh not in pkg_logger.handlers:
                pkg_logger.addHandler(eh)
        if self.ctx.runtime.db is not None:
            await self.ctx.runtime.db.ensure_initialized()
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

        if self.ctx.app_services.broadcaster is not None:
            try:
                aclose = getattr(self.ctx.app_services.broadcaster, "aclose", None)
                if callable(aclose):
                    await aclose()
                else:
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

        if self.ctx.runtime.db is not None:
            try:
                await self.ctx.runtime.db.dispose()
            except Exception as e:
                log.error("SQLiteDatabase 关闭失败: %s", e)

        eh = self.ctx.runtime.error_handler
        if isinstance(eh, logging.Handler):
            logging.getLogger("magnet_harvester").removeHandler(eh)


# ── Sub-builders ────────────────────────────────


def _build_store(db: SQLiteDatabase | None = None):
    """Create the ItemStore backend based on configuration."""
    if settings.STORE_BACKEND == "sqlite":
        backend = SQLiteItemStore(db_path=settings.STORE_DB_PATH, db=db)
        log.info("使用 SQLite 持久化存储: %s", settings.STORE_DB_PATH)
    elif settings.STORE_BACKEND == "memory":
        backend = InMemoryItemStore()
        log.info("使用内存存储")
    else:
        raise ValueError(
            f"STORE_BACKEND={settings.STORE_BACKEND!r} 无效，只支持 'sqlite' 或 'memory'"
        )
    return AsyncItemStore(backend)


def _build_job_store(db: SQLiteDatabase | None = None) -> JobStore:
    """抓取任务与上报事件的持久化（和资源库共用同一个 SQLiteDatabase 引擎）。"""
    return JobStore(db_path=settings.STORE_DB_PATH, db=db)


def _build_qbit_client(db: SQLiteDatabase | None = None):
    try:
        params = inspect.signature(Aria2BridgeClient).parameters
    except (TypeError, ValueError):
        params = {}
    if "db" in params:
        return Aria2BridgeClient(config=settings.aria2, db=db)
    return Aria2BridgeClient(config=settings.aria2)


def _build_core(db: SQLiteDatabase | None = None):
    """Fundamental singletons: infrastructure layer components."""
    site_auth = SiteAuth.from_raw(read_secret(settings.SITE_COOKIES))
    crawler = MagnetCrawler(config=settings.crawler, site_auth=site_auth)
    qbit = _build_qbit_client(db=db)
    classifier = LocalClassifier()
    store = _build_store(db=db)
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
    qbit_probe=None,
):
    """Application services: observability, actions, sync, ingest."""
    try:
        ws_params = inspect.signature(WSBroadcaster).parameters
    except (TypeError, ValueError):
        ws_params = {}
    if "task_manager" in ws_params:
        broadcaster = WSBroadcaster(bus=bus, store=store, task_manager=bg_manager)
    else:
        broadcaster = WSBroadcaster(bus=bus, store=store)
    observability = ObservabilitySnapshot(
        store=store,
        qbit=qbit,
        stats=stats,
        broadcaster=broadcaster,
        error_handler=error_handler,
        classifier=classifier,
        probe=qbit_probe,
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
    """Build the full application runtime with all components wired."""
    db = SQLiteDatabase(settings.STORE_DB_PATH)
    site_auth, crawler, qbit, classifier, store, bus, bg_manager = _build_core(db=db)
    tracker_cache = (
        Path(settings.STORE_DB_PATH).with_suffix(".trackers.json")
        if str(settings.STORE_DB_PATH) != ":memory:"
        else Path.home() / ".cache" / "magnet-harvester" / "trackers.json"
    )
    trackers = TrackerService(
        tracker_cache,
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
    jobs = _build_job_store(db=db)
    qbit_probe = CachedProbe(ttl=10.0, timeout=1.5)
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
        qbit_probe=qbit_probe,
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
            api_key=read_secret(settings.API_KEY),
            stats=stats,
            bg_manager=bg_manager,
            error_handler=error_handler,
            qbit_sync=sync_loop,
            db=db,
            qbit_probe=qbit_probe,
        ),
    )
    ctx.runtime.qbit_runtime = QBitRuntime.from_context(
        ctx,
        settings=settings,
        client_factory=partial(Aria2BridgeClient, db=db, trackers=trackers),
    )
    return AppRuntime(ctx=ctx, sync_loop=sync_loop)
