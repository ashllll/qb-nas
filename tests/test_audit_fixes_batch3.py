"""Batch 3 审计修复回归测试：爬虫、API、Tracker、Ingest、Pipeline、URL 校验与规则重载。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from magnet_harvester.api.routes import router as api_router
from magnet_harvester.bus import NullBus
from magnet_harvester.classifier.local_classifier import LocalClassificationEngine
from magnet_harvester.classifier.rule import FallbackRule, KeywordRule
from magnet_harvester.config import CrawlerConfig
from magnet_harvester.context.app_context import AppContext, AppServices, CoreServices, RuntimeState
from magnet_harvester.jobs import CrawlJob, JobStatus, JobStore
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.page_fetch import (
    PageFetcher,
    _http_cookie_header,
    _prepare_redirect_request,
)
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.services.ingest import IngestService
from magnet_harvester.services.item_queries import ItemQueryExecutor
from magnet_harvester.services.site_auth import build_browser_cookies
from magnet_harvester.services.trackers import TrackerService
from magnet_harvester.services.user_actions import UserActionExecutor
from magnet_harvester.site_walker import MagnetPageWalker
from magnet_harvester.store import InMemoryItemStore
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.url_validator import CrawlTargetAdmission, URLValidationError
from tests.fixtures import asgi_client


# ── BE-3 / BE-7 / BE-11: page_fetch ────────────────────────


async def test_http_first_attaches_host_scoped_cookies_and_blocks_cross_origin_leak():
    """BE-3: HTTP-first 按域名附加 Cookie，跨站重定向不泄漏且不向明文 HTTP 发 Secure Cookie。"""
    cookies = build_browser_cookies({"auth.example": "sid=secret123; theme=dark"})
    assert _http_cookie_header(cookies, "https://auth.example/list") == "sid=secret123; theme=dark"
    assert _http_cookie_header(cookies, "http://auth.example/list") == ""
    assert _http_cookie_header(cookies, "https://other.example/list") == ""

    seen_headers: list[tuple[str, dict | None]] = []

    class RecordingSession:
        async def get(self, url, timeout=None, follow_redirects=False, headers=None):
            seen_headers.append((url, headers))
            if "auth.example" in url:
                return SimpleNamespace(
                    status=302,
                    html_content="",
                    url=url,
                    headers={"Location": "https://other.example/final"},
                )
            return SimpleNamespace(status=200, html_content="<html>ok</html>", url=url, headers={})

    class Ctx:
        async def __aenter__(self):
            return RecordingSession()

        async def __aexit__(self, *exc):
            return None

    fetcher = PageFetcher(
        CrawlerConfig(timeout=5, max_retries=0, per_host_min_interval=0.0),
        http_factory=Ctx,
        cookies=cookies,
    )
    page = await fetcher.fetch("https://auth.example/start", allow_browser=False)
    assert page.ok
    assert seen_headers[0][1] == {"Cookie": "sid=secret123; theme=dark"}
    assert seen_headers[1][1] is None


async def test_browser_fetch_enforces_browser_max_pages_semaphore():
    """BE-7: browser_max_pages 并发信号量真实限制浏览器同时打开的页数。"""
    active = 0
    peak = 0

    class SlowBrowser:
        async def start(self):
            return None

        async def close(self):
            return None

        async def fetch(self, url, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return SimpleNamespace(status=200, html_content="<html>ok</html>", url=url, headers={})

    fetcher = PageFetcher(
        CrawlerConfig(
            timeout=5,
            max_retries=0,
            per_host_min_interval=0.0,
            per_host_concurrency=10,
            browser_max_pages=2,
        ),
        browser_factory=SlowBrowser,
    )
    urls = [f"https://host{i}.example/page" for i in range(6)]
    pages = await asyncio.gather(*(fetcher.fetch(u, browser_first=True) for u in urls))
    assert all(p.ok for p in pages)
    assert peak == 2


def test_prepare_redirect_request_strips_host_and_http2_pseudo_headers():
    """BE-11: 重定向清洗移除 Host 与 HTTP/2 ':' 伪头。"""
    method, headers, body = _prepare_redirect_request(
        302,
        "POST",
        {
            ":authority": "old.example",
            ":method": "POST",
            "Host": "old.example",
            "Authorization": "Bearer abc",
            "User-Agent": "ua",
        },
        b"payload",
        "https://old.example/a",
        "https://new.example/b",
    )
    assert method == "GET"
    assert body is None
    assert ":authority" not in headers
    assert ":method" not in headers
    assert "Host" not in headers
    assert "Authorization" not in headers
    assert headers["User-Agent"] == "ua"


# ── BE-8 / BE-16: api/routes ───────────────────────────────


def test_get_task_falls_back_to_ingest_job_and_items_rejects_synthetic_uncategorized(tmp_path):
    """BE-8 & BE-16: /api/tasks/{job_id} 查得到 Ingest 任务；/api/items?category=未分类 返回 422。"""
    raw_store = InMemoryItemStore()
    asyncio.run(
        raw_store.add(
            MagnetItem(
                hash="a" * 40,
                name="NoCat 2160p",
                magnet=f"magnet:?xt=urn:btih:{'a' * 40}",
                category=None,
                status=TaskStatus.pending,
            )
        )
    )
    store = raw_store
    jobs = JobStore(tmp_path / "jobs.db")
    job = CrawlJob(
        job_id="job-fallback-1",
        batch_id="batch-1",
        url="https://example.com/list",
        depth=1,
        status=JobStatus.done,
        source="ui",
    )
    asyncio.run(jobs.create(job))

    class StubIngest:
        async def get_job(self, job_id: str):
            found = await jobs.get(job_id)
            return found.as_dict() if found else None

    class EmptyBG:
        def get_task(self, _task_id: str):
            return None

    ctx = AppContext(
        core=CoreServices(
            store=store, bus=NullBus(), pipeline=None, crawler=None, classifier=None, qbit=None
        ),
        app_services=AppServices(
            item_queries=ItemQueryExecutor(store=store),
            ingest=StubIngest(),  # type: ignore[arg-type]
        ),
        runtime=RuntimeState(bg_manager=EmptyBG()),
    )
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(api_router)

    with asgi_client(app) as client:
        resp_job = client.get("/api/tasks/job-fallback-1")
        assert resp_job.status_code == 200
        body = resp_job.json()
        assert body["task_id"] == "job-fallback-1"
        assert body["job_id"] == "job-fallback-1"
        assert body["status"] == "done"

        resp_missing = client.get("/api/tasks/nonexistent")
        assert resp_missing.status_code == 404

        resp_uncat = client.get("/api/items", params={"category": "未分类"})
        assert resp_uncat.status_code == 422
    asyncio.run(jobs.dispose())


# ── BE-9: trackers singleflight cancel race ────────────────


async def test_tracker_singleflight_clears_slot_before_cancelling_inflight():
    """BE-9: 最后等待者取消时先清空 _inflight_refresh 再 cancel，新并发调用不会误接被取消任务。"""
    service = TrackerService(cache_path=None, enabled=True)
    bg = BGTaskManager()
    service._task_manager = bg
    started = asyncio.Event()
    calls = 0

    async def slow_fetch():
        nonlocal calls
        calls += 1
        current = calls
        if current == 1:
            started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # 模拟取消清理窗口
                raise
        return ["https://tracker.example/announce"], None

    service._fetch_sources = slow_fetch  # type: ignore[method-assign]

    t1 = asyncio.create_task(service._fetch_sources_singleflight())
    await started.wait()
    t1.cancel()
    await asyncio.sleep(0)  # 让 t1 进入 except CancelledError 并在 await task 上挂起
    # 在 t1 仍在等待旧 task 取消清理期间发起新调用，必须新建而不是复用被取消的 task
    trackers, err = await service._fetch_sources_singleflight()
    assert trackers == ["https://tracker.example/announce"]
    assert err is None
    assert calls == 2
    with pytest.raises(asyncio.CancelledError):
        await t1
    await bg.shutdown()


# ── BE-12: ingest counters & detail_url sanitization ───────


async def test_ingest_preserves_added_counter_on_download_error_and_sanitizes_detail_url(tmp_path):
    """BE-12: 自动下载失败时仍计 added 与 first_item_ms；非 http(s) detail_url 被清洗为 None。"""
    store = InMemoryItemStore()
    jobs = JobStore(tmp_path / "ingest.db")
    bus = NullBus()
    h = "b" * 40

    class FakeClassifier:
        def classify_one(self, name: str) -> dict:
            return {"category": "电影", "save_path": "电影", "confidence": "high", "reason": "rule"}

    class FailingPipeline:
        async def download(self, hashes: list[str]):
            raise RuntimeError("bridge offline")

    class FakeCrawler:
        max_depth = 2

        async def crawl(self, url: str, depth: int = 1):
            yield {
                "type": "found",
                "item": {
                    "hash": h,
                    "name": "Sample.Movie.2160p",
                    "magnet": f"magnet:?xt=urn:btih:{h}",
                    "detail_url": "javascript:alert(1)",
                },
            }
            yield {"type": "done", "total": 1, "url": url, "metrics": {"pages_crawled": 1}}

    svc = IngestService(
        store=store,
        jobs=jobs,
        classifier=FakeClassifier(),  # type: ignore[arg-type]
        crawler=FakeCrawler(),
        bus=bus,
        discovery=DiscoveryTransitions(store=store, bus=bus),
        classification=ClassificationTransitions(store=store, bus=bus),
        pipeline=FailingPipeline(),  # type: ignore[arg-type]
    )
    job = CrawlJob(
        job_id="job-dl-fail",
        batch_id="batch-dl-fail",
        url="https://example.com/list",
        depth=1,
        status=JobStatus.queued,
        source="mac",
    )
    await jobs.create(job)

    await svc._run_job_inner("job-dl-fail")

    saved_job = await jobs.get("job-dl-fail")
    assert saved_job is not None
    assert saved_job.status == JobStatus.error
    assert saved_job.found == 1
    assert saved_job.added == 1
    assert saved_job.first_item_ms is not None

    saved_item = await store.get(h.upper())
    assert saved_item is not None
    assert saved_item.detail_url is None
    await jobs._db.dispose()


# ── BE-13 & BE-15: pipeline rollback & hash normalization ──


async def test_pipeline_stream_classify_rolls_back_omitted_items_and_normalizes_reclassify():
    """BE-13 & BE-15: 分类器漏回条目时从 classifying 回滚；reclassify 归一化大小写/base32 hash。"""
    store = InMemoryItemStore()
    bus = NullBus()
    h1 = "C" * 40
    h2 = "D" * 40
    for h, name in ((h1, "One 2160p"), (h2, "Two 2160p")):
        await store.add(
            MagnetItem(
                hash=h, name=name, magnet=f"magnet:?xt=urn:btih:{h}", status=TaskStatus.pending
            )
        )

    class PartialClassifier:
        async def classify_stream_batch(self, items, on_result=None):
            # 故意只回调 index=0，漏掉 index=1
            if on_result and items:
                on_result(0, {"category": "电影", "save_path": "电影"})

    class DummyCrawler:
        max_depth = 1

    class DummyQbit:
        last_error = None

        async def add_magnet(self, *args):
            return True

        async def ping(self):
            return True

        def close(self):
            return None

        def is_healthy(self):
            return True

    pipeline = HarvestPipeline(
        DummyCrawler(),  # type: ignore[arg-type]
        PartialClassifier(),  # type: ignore[arg-type]
        DummyQbit(),  # type: ignore[arg-type]
        store,
        bus,
        discovery=DiscoveryTransitions(store=store, bus=bus),
        classification=ClassificationTransitions(store=store, bus=bus),
        downloads=DownloadTransitions(store=store, bus=bus),
    )

    # 传入小写 hash 触发 reclassify（归一化匹配 40 位大写存储键）
    await pipeline.reclassify([h1.lower(), h2.lower()])
    item1 = await store.get(h1)
    item2 = await store.get(h2)
    assert item1 is not None and item1.status == TaskStatus.pending and item1.category == "电影"
    # 漏回条目绝不能卡死在 classifying
    assert item2 is not None and item2.status != TaskStatus.classifying

    # UserActionExecutor.reclassify 也归一化传入的 hashes
    recorded: list[list[str]] = []

    class CapturePipeline:
        async def reclassify(self, hashes: list[str]):
            recorded.append(hashes)

    bg = BGTaskManager()
    executor = UserActionExecutor(
        store=store,
        pipeline=CapturePipeline(),  # type: ignore[arg-type]
        task_manager=bg,
        discovery=DiscoveryTransitions(store=store, bus=bus),
        classification=ClassificationTransitions(store=store, bus=bus),
    )
    res = await executor.reclassify([h1.lower(), h1])
    assert res["status"] == "started"
    await asyncio.sleep(0.02)
    assert recorded == [[h1]]
    await bg.shutdown()


# ── BE-19 / BE-21: url_validator / site_walker / rule ──────


async def test_admit_catches_unicode_error_and_walker_validates_cached_host():
    """BE-19: 无效 IDNA 域名抛出 URLValidationError；walker 缓存 host 仍校验每条 URL 形态。"""

    async def bad_idna_resolver(_host: str, _port: int) -> list[str]:
        raise UnicodeError("label empty or too long")

    admission = CrawlTargetAdmission(resolver=bad_idna_resolver)
    with pytest.raises(URLValidationError):
        await admission.admit("https://example.com/page")

    class StubAdmission:
        async def admit(self, url: str) -> str:
            return url

    walker = MagnetPageWalker(
        root_url="https://ok.example/list",
        depth=1,
        config=CrawlerConfig(),
        fetcher=PageFetcher(CrawlerConfig()),
        admission=StubAdmission(),
    )
    assert await walker._admit("https://ok.example/list") == "https://ok.example/list"
    with pytest.raises(URLValidationError):
        await walker._admit("https://user:pass@ok.example/details/1")


def test_inline_keyword_rule_is_skipped_by_reload_rules():
    """BE-21: 内联 KeywordRule 暴露 reloadable=False，reload_rules() 不误报 failed_rules。"""
    engine = LocalClassificationEngine(
        rule_chain=[
            KeywordRule(keywords=[{"keyword": "matrix", "category": "电影"}]),
            FallbackRule(),
        ]
    )
    result = engine.reload_rules()
    assert result["failed_rules"] == []
    assert result["rules_reloaded"] == 0
