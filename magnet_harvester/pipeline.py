"""
HarvestPipeline — 爬取→分类→下载管道（深模块）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable, List, Protocol

from magnet_harvester.bus import Event, EventType, MessageBus
from magnet_harvester.context.app_context import BackgroundTaskSpawner
from magnet_harvester.crawler import CrawlPhase
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.store import ItemStore
from magnet_harvester.utils.infohash import normalize_infohash
from magnet_harvester.utils.url_validator import sanitize_detail_url
from magnet_harvester.utils.bg_tasks import BGTaskManager

log = logging.getLogger(__name__)


# ── Phase Protocols ──────────────────────────


class PipelineProtocol(Protocol):
    async def start_crawl(
        self, url: str, *, depth: int = 1, auto_download: bool = False
    ) -> dict: ...
    async def ingest(
        self, items: List[MagnetItem], *, auto_download: bool = False
    ) -> List[str]: ...
    async def execute(self, url: str, depth: int = 1, auto_download: bool = False): ...
    async def admit_crawl_target(self, url: str) -> str: ...
    async def download(self, hashes: list[str]): ...
    async def reclassify(self, hashes: list[str]): ...
    async def recover_interrupted(self) -> int: ...
    def max_crawl_depth(self) -> int: ...


class UsageStats(Protocol):
    def as_dict(self) -> dict: ...


class ClassifyPhase(Protocol):
    async def classify_stream_batch(
        self, items: List[dict], on_result: Callable[[int, dict], None] | None = None
    ) -> None: ...
    @property
    def usage(self) -> UsageStats: ...
    def get_cache_stats(self) -> dict: ...


class DownloadPhase(Protocol):
    last_error: str | None

    async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool: ...
    async def ping(self) -> bool: ...
    def close(self): ...
    def is_healthy(self) -> bool: ...


class HarvestPipeline:
    def __init__(
        self,
        crawler: CrawlPhase,
        classifier: ClassifyPhase,
        qbit: DownloadPhase,
        store: ItemStore,
        bus: MessageBus,
        task_manager: BackgroundTaskSpawner | None = None,
        discovery: DiscoveryTransitions | None = None,
        classification: ClassificationTransitions | None = None,
        downloads: DownloadTransitions | None = None,
    ):
        self._crawler = crawler
        self._classifier = classifier
        self._qbit = qbit
        self._store = store
        self._bus = bus
        self._task_manager = task_manager
        self._discovery = discovery or DiscoveryTransitions(store=store, bus=bus)
        self._classification = classification or ClassificationTransitions(store=store, bus=bus)
        self._downloads = downloads or DownloadTransitions(store=store, bus=bus)
        self._submitting_hashes: set[str] = set()

    def _spawn(self, coro, *, name: str | None = None) -> asyncio.Task:
        task = BGTaskManager.spawn(coro, task_manager=self._task_manager, name=name)
        # 确保 task 始终携带 task_id (UUID), 不要回退到 task.get_name()
        if not hasattr(task, "task_id"):
            import uuid as _uuid

            try:
                task.task_id = _uuid.uuid4().hex
            except AttributeError:
                log.warning(
                    "无法在 task 上设置 task_id 动态属性，task 类型: %s",
                    type(task).__name__,
                )
        return task

    @staticmethod
    def _item_from_event(raw: dict, *, root_url: str) -> MagnetItem | None:
        """把取页事件里的一条磁力转成资源库条目。

        - infohash 归一化（hex 大小写、base32 都归到同一键）：同一磁力换写法也只留一条。
        - ``source_url`` 记用户提交的根 URL，``detail_url`` 记磁力真正所在的详情页，
          这样资源库能看出「来自哪个网址」，也留得下更细的出处。
        取页解析可能给出额外字段（如 reason/metrics），这里只取资源库认识的字段。
        """
        normalized = normalize_infohash(raw.get("hash"))
        if not normalized:
            # 无法归一（例如测试夹具/历史数据里的短哈希）：保留原值大小写归一，
            # 宁可入库也不丢条目；能做到跨写法去重时上面的 normalize 已生效。
            fallback = str(raw.get("hash") or "").strip().upper()
            if not fallback:
                log.warning("跳过缺少 infohash 的条目: %s", str(raw)[:200])
                return None
            log.warning("infohash 无法归一，按原值入库: %s", fallback[:64])
            normalized = fallback
        page_url = str(raw.get("source_url") or "").strip()
        raw_detail_url = str(raw.get("detail_url") or "").strip()
        if not raw_detail_url and page_url and page_url != root_url:
            raw_detail_url = page_url
        detail_url = sanitize_detail_url(raw_detail_url)
        if raw_detail_url and detail_url is None:
            log.warning("拦截不安全或无效的 detail_url: %s", raw_detail_url[:120])
        return MagnetItem(
            hash=normalized,
            name=str(raw.get("name") or f"Unknown_{normalized[:8]}"),
            magnet=str(raw.get("magnet") or f"magnet:?xt=urn:btih:{normalized}"),
            size=raw.get("size"),
            source_url=root_url,
            detail_url=detail_url,
            batch_id=raw.get("batch_id"),
            source_kind=str(raw.get("source_kind") or "crawl"),
        )

    async def ingest(
        self,
        items: List[MagnetItem],
        *,
        auto_download: bool = False,
    ) -> List[str]:
        """外部来源（Mac 上报等）已解析好的条目：入库 → 分类，默认不下载。"""
        new_hashes: List[str] = []
        for item in items:
            normalized = normalize_infohash(item.hash)
            if not normalized:
                log.warning("跳过无法识别的 infohash: %s", item.hash)
                continue
            candidate = (
                item if normalized == item.hash else item.model_copy(update={"hash": normalized})
            )
            if await self._discovery.found(candidate):
                new_hashes.append(candidate.hash)
        if not new_hashes:
            return []
        stored = await self._store.get_many(new_hashes)
        stored_items = [stored[h] for h in new_hashes if h in stored]
        await self._stream_classify(stored_items)
        if auto_download:
            await self._download_items(new_hashes)
        return new_hashes

    async def start_crawl(
        self,
        url: str,
        *,
        depth: int = 1,
        auto_download: bool = False,
    ) -> dict:
        url = url.strip()
        if not url:
            return {"status": "error", "reason": "url 不能为空"}
        try:
            await self.admit_crawl_target(url)
        except ValueError as exc:
            return {"status": "error", "reason": str(exc)}

        effective_depth = max(1, min(int(depth), self.max_crawl_depth()))
        task = self._spawn(
            self.execute(url, depth=effective_depth, auto_download=auto_download),
            name=f"crawl:{url[:40]}",
        )
        task_id = getattr(task, "task_id", None)
        if task_id is None:
            import uuid as _uuid

            task_id = _uuid.uuid4().hex
        return {"status": "started", "url": url, "depth": effective_depth, "task_id": task_id}

    async def admit_crawl_target(self, url: str) -> str:
        return await self._crawler.admit_url(url)

    def max_crawl_depth(self) -> int:
        return self._crawler.max_depth

    async def execute(self, url: str, depth: int = 1, auto_download: bool = False):
        try:
            await self._bus.emit(Event(EventType.CRAWL_START, {"url": url}))
            new_hashes: List[str] = []

            async for msg in self._crawler.crawl(url, depth=depth):
                t = msg["type"]
                if t == "found":
                    try:
                        item = self._item_from_event(msg.get("item") or {}, root_url=url)
                        if item is None:
                            continue
                        if await self._discovery.found(item):
                            new_hashes.append(item.hash)
                    except Exception:
                        log.exception(
                            "Crawl found handler failed for url=%s, raw_item=%s",
                            url,
                            msg.get("item", msg),
                        )
                        await self._bus.emit(
                            Event(
                                EventType.CRAWL_ERROR,
                                {"error": "found_handler_failed", "url": url, "msg": msg},
                            )
                        )
                elif t == "progress":
                    # 与 error 分支一致：剥离 data 中的 type 键，事件类型恒为 crawl_progress
                    await self._bus.emit(
                        Event(
                            EventType.CRAWL_PROGRESS,
                            {k: v for k, v in msg.items() if k != "type"},
                        )
                    )
                elif t == "error":
                    # 爬虫消息携带 type="error"，会覆盖事件类型（Event.as_dict 中 data 后展开）；
                    # 剥离该键，保证前端能识别 crawl_error 并复位爬取状态。
                    await self._bus.emit(
                        Event(
                            EventType.CRAWL_ERROR,
                            {k: v for k, v in msg.items() if k != "type"},
                        )
                    )
                elif t == "done":
                    await self._bus.emit(
                        Event(EventType.CRAWL_DONE, {"total": msg["total"], "url": msg["url"]})
                    )

            if not new_hashes:
                return

            stored = await self._store.get_many(new_hashes)
            items = [stored[h] for h in new_hashes if h in stored]
            await self._stream_classify(items)

            if auto_download:
                await self._download_items(new_hashes)
        except Exception:
            log.exception("execute() 顶层异常 url=%s depth=%d", url, depth)
            await self._bus.emit(
                Event(
                    EventType.CRAWL_ERROR,
                    {"error": "pipeline_execute_failed", "url": url, "depth": depth},
                )
            )
            raise

    async def _stream_classify(self, items: List[MagnetItem]):
        if not items:
            return
        index_to_hash = {i: item.hash for i, item in enumerate(items)}
        classify_input = [{"index": i, "name": item.name} for i, item in enumerate(items)]

        results = await asyncio.gather(
            *[self._classification.started(item.hash) for item in items],
            return_exceptions=True,
        )
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                log.error("classification_started failed for %s: %s", items[i].hash, result)

        await self._bus.emit(Event(EventType.CLASSIFY_START, {"count": len(items)}))
        result_events: dict[int, asyncio.Task] = {}
        received_indices: set[int] = set()

        def on_result(index: int, result: dict):
            if index in result_events:
                log.warning(
                    "on_result callback 对 index=%d 重复调用，已跳过 (避免 task 泄漏)", index
                )
                return
            received_indices.add(index)
            h = index_to_hash.get(index)
            if h:
                result_events[index] = self._spawn(
                    self._classification.classified(h, result),
                    name=f"classify:{h}",
                )

        try:
            await self._classifier.classify_stream_batch(classify_input, on_result=on_result)
        except (Exception, asyncio.CancelledError) as exc:
            is_cancel = isinstance(exc, asyncio.CancelledError)
            if is_cancel:
                log.warning(
                    "classify_stream_batch 被取消, 取消 %d 个 spawned task 并安全回滚",
                    len(result_events),
                )
            else:
                log.exception(
                    "classify_stream_batch 失败, 取消 %d 个 spawned task", len(result_events)
                )
            for t in result_events.values():
                if not t.done():
                    t.cancel()
            if result_events:
                await asyncio.shield(
                    asyncio.gather(*result_events.values(), return_exceptions=True)
                )
            await asyncio.shield(
                self._rollback_unclassified(
                    items, result_events, "分类任务被取消" if is_cancel else str(exc)
                )
            )
            raise
        if result_events:
            results = await asyncio.gather(*result_events.values(), return_exceptions=True)
            for index, result in zip(result_events.keys(), results):
                if isinstance(result, Exception):
                    h = index_to_hash.get(index)
                    log.error("classified result event failed for %s: %s", h, result)
                    if h:
                        await self._classification.failed(h, str(result))
        if len(received_indices) < len(items):
            await self._rollback_unclassified(items, result_events, "分类器未返回结果")
        await self._bus.emit(Event(EventType.CLASSIFY_ALL_DONE, {}))

    async def _rollback_unclassified(
        self,
        items: List[MagnetItem],
        result_events: dict[int, asyncio.Task],
        error_msg: str,
    ) -> None:
        """回退未完成分类回调的条目到 pending 状态。

        竞态安全：调用方已 await 所有 task，故 store 状态已是最终态。
        仅回退状态仍为 classifying 的条目——已完成的 classified() 回调
        会将状态改为 pending+category，不应被覆盖。
        """
        latest = await self._store.get_many([item.hash for item in items])
        for i, item in enumerate(items):
            t = result_events.get(i)
            if t is not None and t.done():
                if not t.cancelled() and t.exception() is None:
                    continue
            # 前置状态检查：仅回退仍处于 classifying 的条目
            current = latest.get(item.hash)
            if current is None or current.status != TaskStatus.classifying:
                continue
            try:
                await self._classification.failed(item.hash, error_msg)
            except Exception as rollback_exc:
                log.error(
                    "classification_failed rollback 失败 for %s: %s",
                    item.hash,
                    rollback_exc,
                )

    async def _download_items(self, hashes: List[str], concurrency: int = 3):
        if not hashes:
            return
        hashes = list(dict.fromkeys(hashes))
        # 快照只提供名称和磁力；分类及提交状态必须在每次实际提交前重新确认。
        prepared = await self._store.get_many(hashes)
        semaphore = asyncio.Semaphore(concurrency)
        try:
            # 按条目数动态计算超时：30s 基础 + 每条 15s
            dynamic_timeout = min(30.0 + len(hashes) * 15.0, 300.0)
            # 桥接串行提交且会在上游超时后确认任务，必须留足完整恢复窗口。
            submission_timeout = getattr(self._qbit, "submission_timeout", None)
            if submission_timeout is not None:
                dynamic_timeout = 30.0 + len(hashes) * submission_timeout
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(self._download_single_item(h, prepared.get(h), semaphore) for h in hashes),
                    return_exceptions=True,
                ),
                timeout=dynamic_timeout,
            )
            for i, result in enumerate(results):
                if isinstance(result, asyncio.CancelledError):
                    log.warning("下载取消 %s", hashes[i])
                elif isinstance(result, Exception):
                    log.error("下载失败 %s: %s", hashes[i], result)
        except asyncio.TimeoutError:
            # 单项任务只回退自己认领的状态，不碰被跳过或正在其他请求中提交的记录。
            log.warning("批量下载超时 (%d 条目)", len(hashes))

    async def _download_single_item(
        self, hash_key: str, item: MagnetItem | None, semaphore: asyncio.Semaphore
    ) -> None:
        if item is None or hash_key in self._submitting_hashes:
            return
        # 跨越 classified → pending → submitting 的事件 await，防止并发重试重复认领。
        self._submitting_hashes.add(hash_key)
        try:
            async with semaphore:
                latest = await self._store.get(hash_key) or item
                if latest.category_locked and latest.category:
                    # 尊重用户手动分类：跳过提交前自动重分类，避免抹除手动设置与路径。
                    classified = latest
                else:
                    try:
                        if not await self._classification.started(hash_key):
                            return
                        result: dict | None = None

                        def on_result(index: int, value: dict) -> None:
                            nonlocal result
                            if index == 0 and result is None:
                                result = value

                        await self._classifier.classify_stream_batch(
                            [{"index": 0, "name": latest.name}], on_result=on_result
                        )
                        category = result.get("category") if result is not None else None
                        if not isinstance(category, str) or not category.strip():
                            raise ValueError("提交前分类结果缺少 category")
                        classified = await self._classification.classified(hash_key, result)
                        if classified is None:
                            raise ValueError("提交前分类结果未能保存")
                    except (Exception, asyncio.CancelledError) as exc:
                        await asyncio.shield(
                            self._classification.failed(hash_key, f"提交前分类失败：{exc}")
                        )
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        return

                try:
                    if not await self._downloads.submitting(hash_key):
                        return
                    ok = await self._qbit.add_magnet(
                        classified.magnet, classified.category, classified.save_path or ""
                    )
                    if ok:
                        await self._downloads.submitted(hash_key)
                    else:
                        await self._downloads.failed(
                            hash_key,
                            self._qbit.last_error or "下载器返回失败",
                            expected_statuses={TaskStatus.adding},
                        )
                except (Exception, asyncio.CancelledError) as exc:
                    await asyncio.shield(
                        self._downloads.failed(
                            hash_key,
                            str(exc) or "下载被取消",
                            expected_statuses={TaskStatus.adding},
                        )
                    )
                    if isinstance(exc, asyncio.CancelledError):
                        raise
        finally:
            self._submitting_hashes.discard(hash_key)

    async def reclassify(self, hashes: List[str]):
        hashes = list(dict.fromkeys(normalize_infohash(h) or h for h in hashes))
        stored = await self._store.get_many(hashes)
        items = [
            item
            for h in hashes
            if (item := stored.get(h)) is not None
            and item.status
            not in {
                TaskStatus.adding,
                TaskStatus.queued,
                TaskStatus.downloading,
                # 已暂停 = 种子已经在 qB 里，重新分类不能把它从下载状态里踢回 pending
                TaskStatus.paused,
                TaskStatus.success,
                TaskStatus.classifying,
            }
        ]
        if not items:
            return
        await self._stream_classify(items)

    async def download(self, hashes: List[str]):
        await self._download_items(hashes)

    async def recover_interrupted(self) -> int:
        """启动时回收「加入 qB」被中断的半截条目（见 DownloadTransitions）。"""
        recover = getattr(self._downloads, "recover_interrupted", None)
        if recover is None:
            return 0
        return await recover()

    def replace_download_phase(self, new_qbit: DownloadPhase):
        """Hot-swap the download phase (e.g. when download-center (aria2) config changes)."""
        if new_qbit is None:
            raise ValueError("new_qbit must not be None")
        self._qbit = new_qbit
