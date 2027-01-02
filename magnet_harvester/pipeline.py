"""
HarvestPipeline — 爬取→分类→下载管道（批量单事务分类落盘，消除逐条 WAL 写放大与 WS 爆发）
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Callable, List, Protocol

from magnet_harvester.bus import Event, EventType, MessageBus
from magnet_harvester.crawler import CrawlPhase
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.store import ItemStore
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.infohash import normalize_infohash
from magnet_harvester.utils.url_validator import sanitize_detail_url

log = logging.getLogger(__name__)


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
        task_manager: BGTaskManager | None = None,
        discovery: DiscoveryTransitions | None = None,
        classification: ClassificationTransitions | None = None,
        downloads: DownloadTransitions | None = None,
        qbit_sync: object | None = None,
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
        self._qbit_sync = qbit_sync
        self._submitting_hashes: set[str] = set()

    def attach_sync_loop(self, qbit_sync: object | None) -> None:
        self._qbit_sync = qbit_sync

    def _spawn(self, coro, *, name: str | None = None) -> asyncio.Task:
        task = BGTaskManager.spawn(coro, task_manager=self._task_manager, name=name)
        if not hasattr(task, "task_id"):
            try:
                task.task_id = uuid.uuid4().hex
            except AttributeError:
                log.warning("无法在 task 上设置 task_id，类型: %s", type(task).__name__)
        return task

    @staticmethod
    def _item_from_event(raw: dict, *, root_url: str) -> MagnetItem | None:
        normalized = normalize_infohash(raw.get("hash"))
        if not normalized:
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
        """外部来源已解析条目：单事务批量入库 → 批量分类，默认不下载。"""
        candidates: List[MagnetItem] = []
        for item in items:
            normalized = normalize_infohash(item.hash)
            if not normalized:
                log.warning("跳过无法识别的 infohash: %s", item.hash)
                continue
            candidates.append(
                item if normalized == item.hash else item.model_copy(update={"hash": normalized})
            )
        added = await self._discovery.found_many(candidates)
        if not added:
            return []
        new_hashes = [item.hash for item in added]
        await self._stream_classify(added)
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
        task_id = getattr(task, "task_id", None) or uuid.uuid4().hex
        return {"status": "started", "url": url, "depth": effective_depth, "task_id": task_id}

    async def admit_crawl_target(self, url: str) -> str:
        return await self._crawler.admit_url(url)

    def max_crawl_depth(self) -> int:
        return self._crawler.max_depth

    async def execute(self, url: str, depth: int = 1, auto_download: bool = False):
        found_items: List[MagnetItem] = []
        try:
            await self._bus.emit(Event(EventType.CRAWL_START, {"url": url}))
            done_payload: dict | None = None

            async for msg in self._crawler.crawl(url, depth=depth):
                t = msg["type"]
                if t == "found":
                    try:
                        item = self._item_from_event(msg.get("item") or {}, root_url=url)
                        if item is not None:
                            found_items.append(item)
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
                    await self._bus.emit(
                        Event(
                            EventType.CRAWL_PROGRESS,
                            {k: v for k, v in msg.items() if k != "type"},
                        )
                    )
                elif t == "error":
                    await self._bus.emit(
                        Event(
                            EventType.CRAWL_ERROR,
                            {k: v for k, v in msg.items() if k != "type"},
                        )
                    )
                elif t == "done":
                    done_payload = {"total": msg["total"], "url": msg["url"]}

            added = await self._discovery.found_many(found_items)
            found_items.clear()
            if done_payload is not None:
                await self._bus.emit(Event(EventType.CRAWL_DONE, done_payload))
            if not added:
                return
            await self._stream_classify(added)
            if auto_download:
                await self._download_items([item.hash for item in added])
        except asyncio.CancelledError:
            if found_items:
                snapshot = list(found_items)
                found_items.clear()

                async def _persist_found() -> None:
                    try:
                        await self._discovery.found_many(snapshot)
                    except Exception:
                        log.debug("取消退出前补存已发现条目失败", exc_info=True)

                try:
                    await asyncio.shield(_persist_found())
                except BaseException:
                    log.debug("取消退出前等待补存已发现条目被中断", exc_info=True)
            raise
        except Exception:
            if found_items:
                try:
                    await self._discovery.found_many(found_items)
                except Exception:
                    log.debug("异常退出前补存已发现条目失败", exc_info=True)
            log.exception("execute() 顶层异常 url=%s depth=%d", url, depth)
            await self._bus.emit(
                Event(
                    EventType.CRAWL_ERROR,
                    {"error": "pipeline_execute_failed", "url": url, "depth": depth},
                )
            )
            raise

    async def _stream_classify(
        self, items: List[MagnetItem], *, exclude_category_locked: bool = False
    ):
        """批量两阶段落盘分类：1 次批量 started + 0 逐条 task + 1 次批量 classified。"""
        if not items:
            return
        all_hashes = [item.hash for item in items]

        try:
            if exclude_category_locked:
                claimed = await self._classification.started_many(
                    all_hashes, exclude_category_locked=True
                )
            else:
                claimed = await self._classification.started_many(all_hashes)
        except Exception as exc:
            log.error("classification started_many failed: %s", exc)
            return

        claimed_hashes_set = {c.hash if hasattr(c, "hash") else str(c) for c in (claimed or ())}
        seen_claimed: set[str] = set()
        claimed_items: List[MagnetItem] = []
        for item in items:
            if item.hash in claimed_hashes_set and item.hash not in seen_claimed:
                seen_claimed.add(item.hash)
                claimed_items.append(item)
        if not claimed_items:
            return

        index_to_hash = {i: item.hash for i, item in enumerate(claimed_items)}
        classify_input = [{"index": i, "name": item.name} for i, item in enumerate(claimed_items)]
        claimed_hashes = [item.hash for item in claimed_items]
        collected: dict[int, dict] = {}

        def on_result(index: int, result: dict):
            if index in collected:
                log.warning("on_result 对 index=%d 重复调用，已跳过", index)
                return
            if index in index_to_hash:
                collected[index] = result

        try:
            await self._bus.emit(Event(EventType.CLASSIFY_START, {"count": len(claimed_items)}))
            await self._classifier.classify_stream_batch(classify_input, on_result=on_result)
        except (Exception, asyncio.CancelledError) as exc:
            is_cancel = isinstance(exc, asyncio.CancelledError)
            err_msg = "分类任务被取消" if is_cancel else str(exc)
            if is_cancel:
                log.warning("分类阶段被取消，安全回滚 %d 条", len(claimed_hashes))
            else:
                log.exception("分类阶段失败，安全回滚 %d 条", len(claimed_hashes))
            await asyncio.shield(self._classification.failed_many(claimed_hashes, err_msg))
            raise

        pairs = [(index_to_hash[idx], res) for idx, res in collected.items()]
        missing_hashes = [item.hash for i, item in enumerate(claimed_items) if i not in collected]
        if pairs:
            try:
                await self._classification.classified_many(pairs)
            except (Exception, asyncio.CancelledError) as exc:
                is_cancel = isinstance(exc, asyncio.CancelledError)
                err_msg = "分类保存被取消" if is_cancel else str(exc)
                log.error("classified_many 失败: %s", err_msg)
                # 同时回滚 pairs 与 missing_hashes（全部未落盘的 claimed_hashes）
                await asyncio.shield(self._classification.failed_many(claimed_hashes, err_msg))
                if is_cancel:
                    raise
                missing_hashes = []

        if missing_hashes:
            await asyncio.shield(
                self._classification.failed_many(missing_hashes, "分类器未返回结果")
            )
        await self._bus.emit(Event(EventType.CLASSIFY_ALL_DONE, {}))

    async def _download_items(self, hashes: List[str], concurrency: int = 3):
        if not hashes:
            return
        hashes = list(dict.fromkeys(hashes))
        prepared = await self._store.get_many(hashes)
        semaphore = asyncio.Semaphore(concurrency)
        try:
            dynamic_timeout = min(30.0 + len(hashes) * 15.0, 300.0)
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
            log.warning("批量下载超时 (%d 条目)", len(hashes))

    async def _download_single_item(
        self,
        hash_key: str,
        item: MagnetItem | None,
        semaphore: asyncio.Semaphore,
    ) -> None:
        if item is None or hash_key in self._submitting_hashes:
            return
        self._submitting_hashes.add(hash_key)
        try:
            async with semaphore:
                latest = await self._store.get(hash_key) or item
                if latest.category_locked and latest.category:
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
                        if self._qbit_sync is not None:
                            wake = getattr(self._qbit_sync, "wake", None)
                            if callable(wake):
                                wake()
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

    async def reclassify(self, hashes: List[str], *, exclude_category_locked: bool = False):
        hashes = list(dict.fromkeys(normalize_infohash(h) or h for h in hashes))
        stored = await self._store.get_many(hashes)
        items = [
            item
            for h in hashes
            if (item := stored.get(h)) is not None
            and not (exclude_category_locked and item.category_locked)
            and item.status
            not in {
                TaskStatus.adding,
                TaskStatus.queued,
                TaskStatus.downloading,
                TaskStatus.paused,
                TaskStatus.success,
                TaskStatus.classifying,
            }
        ]
        if not items:
            return
        await self._stream_classify(items, exclude_category_locked=exclude_category_locked)

    async def download(self, hashes: List[str]):
        await self._download_items(hashes)

    async def recover_interrupted(self) -> int:
        recover = getattr(self._downloads, "recover_interrupted", None)
        return await recover() if recover is not None else 0

    def replace_download_phase(self, new_qbit: DownloadPhase):
        if new_qbit is None:
            raise ValueError("new_qbit must not be None")
        self._qbit = new_qbit
