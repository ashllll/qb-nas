"""第二轮全栈对抗审计修复回归测试（P0 / P1 / P2 / Perf）。"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from magnet_harvester.api.websocket import _CLIENT_QUEUE_MAX, WSBroadcaster
from magnet_harvester.aria2_client import Aria2BridgeClient
from magnet_harvester.bus import EventType, MessageBus
from magnet_harvester.config import Aria2Config, CrawlerConfig
from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.errors import ErrorCategory, _category_from_logger_name
from magnet_harvester.magnet_parser import extract_from_text
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.page_fetch import PageFetch
from magnet_harvester.services.site_auth import _parse_cookie_string
from magnet_harvester.services.trackers import TrackerService
from magnet_harvester.site_walker import MagnetPageWalker
from magnet_harvester.store import InMemoryItemStore, SQLiteItemStore
from magnet_harvester.transitions import ClassificationTransitions, DownloadTransitions
from magnet_harvester.utils import auth as auth_mod
from magnet_harvester.utils.url_validator import CrawlTargetAdmission, URLValidationError

HASH_A = "A" * 40
HASH_B = "B" * 40
HASH_C = "C" * 40


def _item(
    h: str,
    *,
    name: str = "Movie 2160p",
    category: str | None = "电影",
    status: TaskStatus = TaskStatus.pending,
    created_at: datetime | None = None,
) -> MagnetItem:
    ts = created_at or datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    return MagnetItem(
        hash=h,
        name=name,
        magnet=f"magnet:?xt=urn:btih:{h}",
        category=category,
        status=status,
        created_at=ts,
        updated_at=ts,
    )


@pytest.mark.asyncio
async def test_removed_torrent_reconcile_is_idempotent_no_wal_ws_storm():
    """P0 #1: 已标记移除的条目在后续轮询不再重复 UPDATE 或广播 STORE_CHANGED。"""
    store = InMemoryItemStore()
    bus = MessageBus()
    events: list[EventType] = []

    async def capture(ev):
        events.append(ev.type)

    bus.subscribe(None, capture)
    transitions = DownloadTransitions(store, bus)
    await store.add(_item(HASH_A, status=TaskStatus.downloading))

    item1 = await store.get(HASH_A)
    assert item1 is not None
    assert await transitions.reconcile_snapshot(HASH_A, item1, None, was_removed=True) is True
    item2 = await store.get(HASH_A)
    assert item2 is not None
    assert item2.status == TaskStatus.error
    assert item2.torrent_state == "removed"
    ver_after_first = item2.version
    events.clear()

    # 第二轮再次收到 was_removed=True，必须短路返回 False 且不涨 version、不发事件
    assert await transitions.reconcile_snapshot(HASH_A, item2, None, was_removed=True) is False
    item3 = await store.get(HASH_A)
    assert item3 is not None
    assert item3.version == ver_after_first
    assert events == []
    await store.close()


@pytest.mark.asyncio
async def test_fts5_nul_byte_query_does_not_crash():
    """P0 #2: 查询串含 NUL 字节不得触发 SQLite FTS5 unterminated string 500 崩溃。"""
    store = InMemoryItemStore()
    await store.add(_item(HASH_A, name="Alpha Needle 2160p"))
    total, items, _, _ = await store.query_items_page(q="abc\x00def")
    assert total == 0
    assert items == []
    found = await store.search("abc\x00def")
    assert found == []
    await store.close()


@pytest.mark.asyncio
async def test_strict_auth_rate_limit_blocks_valid_key_after_lockout(monkeypatch):
    """P0 #3: 超过每分钟认证失败上限后，即使猜中正确 X-API-Key 也必须先被 429 拦截。"""
    from fastapi import HTTPException
    from limits import parse as parse_limit
    from limits.storage import MemoryStorage
    from limits.strategies import MovingWindowRateLimiter

    fresh = MovingWindowRateLimiter(MemoryStorage())
    monkeypatch.setattr(auth_mod, "_auth_fail_limiter", fresh)
    monkeypatch.setattr(auth_mod, "_AUTH_FAIL_LIMIT", parse_limit("2/minute"))

    def make_req(key: str):
        app_state = SimpleNamespace(ctx=object())
        return SimpleNamespace(
            app=SimpleNamespace(state=app_state),
            client=SimpleNamespace(host="198.51.100.7"),
            headers={"host": "192.168.1.10:8899", "x-api-key": key},
            url=SimpleNamespace(scheme="http"),
        )

    monkeypatch.setattr(auth_mod.settings, "AUTH_MODE", "strict")
    monkeypatch.setattr(auth_mod.settings, "API_KEY", "super-secret-key")

    # 正常请求不消耗失败额度
    await auth_mod.require_api_key(make_req("super-secret-key"))

    # 连续两次错误密钥打满限流窗口，第三次错误触发 429
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            await auth_mod.require_api_key(make_req("wrong"))
        assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        await auth_mod.require_api_key(make_req("wrong"))
    assert exc.value.status_code == 429

    # 处于限流窗口内，即使提交正确密钥也必须返回 429（封死在线爆破预言机）
    with pytest.raises(HTTPException) as exc:
        await auth_mod.require_api_key(make_req("super-secret-key"))
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_update_many_duplicate_hash_preserves_order_and_db_consistency():
    """P1 #4: update_many 对同一 hash 不同字段签名的交错更新不得乱序或丢更新。"""
    store = InMemoryItemStore()
    await store.add(_item(HASH_A, status=TaskStatus.classifying, category=None))
    await store.add(_item(HASH_B, status=TaskStatus.classifying, category=None))

    updates = [
        (HASH_B, {"status": TaskStatus.pending}),
        (HASH_A, {"category": "电影"}),
        (HASH_A, {"status": TaskStatus.pending}),
    ]
    updated = await store.update_many(updates, expected_statuses={TaskStatus.classifying})
    assert len(updated) == 3

    row_a = await store.get(HASH_A)
    assert row_a is not None
    assert row_a.category == "电影"
    assert row_a.status == TaskStatus.pending
    assert row_a.version == 2

    # classified_many 对重复 hash 去重并兜底空分类
    bus = MessageBus()
    cls_t = ClassificationTransitions(store, bus)
    await store.update(HASH_A, status=TaskStatus.classifying)
    res = await cls_t.classified_many(
        [
            (HASH_A, {"category": "", "save_path": "p1"}),
            (HASH_A, {"category": "纪录片", "save_path": "p2"}),
        ]
    )
    assert len(res) == 1
    assert res[0].category == "其他"
    await store.close()


@pytest.mark.asyncio
async def test_walker_fetch_many_early_close_no_taskgroup_generatorexit():
    """P1 #5: 提前中断 MagnetPageWalker._fetch_many 并 aclose 不得抛 BaseExceptionGroup。"""
    started = asyncio.Event()
    gate = asyncio.Event()

    class SlowFetcher:
        async def fetch(self, url, *, allow_browser=False, browser_first=False):
            if url.endswith("/1"):
                return PageFetch(url=url, html="<html>ok</html>", status=200, via="http")
            started.set()
            await gate.wait()
            return PageFetch(url=url, html="<html>late</html>", status=200, via="http")

    walker = MagnetPageWalker(
        root_url="https://example.com/",
        depth=1,
        config=CrawlerConfig(per_host_concurrency=2),
        fetcher=SlowFetcher(),
        admission=CrawlTargetAdmission(),
    )
    walker._admitted_hosts.add("example.com")

    gen = walker._fetch_many(["https://example.com/1", "https://example.com/2"])
    first = await anext(gen)
    assert first.ok
    await gen.aclose()


def test_magnet_parser_quote_boundary_dn_upgrade_and_entity_spaces():
    """P1 #6: 闭合引号后裸磁力、同哈希 dn 升级、HTML 实体编码带空格 dn 全部正确提取。"""
    # 1) 前文闭合引号 + 空格 + 裸磁力不得被丢弃
    res1 = extract_from_text(f'Click "here" magnet:?xt=urn:btih:{HASH_A} and then "next"')
    assert len(res1) == 1
    assert res1[0]["hash"] == HASH_A

    # 2) 不得跨 HTML 标签吞入 </span><a href=
    res2 = extract_from_text(
        f'<span>"Download" magnet:?xt=urn:btih:{HASH_A}&dn=Movie.4K</span><a href="x">ok</a>'
    )
    assert len(res2) == 1
    assert res2[0]["name"] == "Movie.4K"
    assert "</span>" not in res2[0]["magnet"]

    # 3) 裸磁力在先、带 dn= 磁力在后，必须升级保留 dn 标题
    res3 = extract_from_text(
        f'<button data-m="magnet:?xt=urn:btih:{HASH_A}">copy</button>'
        f'<a href="magnet:?xt=urn:btih:{HASH_A}&amp;dn=Awesome.2160p">dl</a>'
    )
    assert len(res3) == 1
    assert res3[0]["has_dn"] is True
    assert res3[0]["name"] == "Awesome.2160p"

    # 4) 实体编码磁力在 href 引号内含空格时完整保留标题
    res4 = extract_from_text(
        f'<a href="magnet&#58;&#63;xt=urn:btih:{HASH_A}&amp;dn=My Movie 2160p">dl</a>'
    )
    assert len(res4) == 1
    assert res4[0]["name"] == "My Movie 2160p"


@pytest.mark.asyncio
async def test_ws_broadcaster_drains_init_backlog_without_1013_kick():
    """P1 #7: init 期间积压超过 32 条事件时，sender 排空前不得被 1013 误踢。"""
    bus = MessageBus()
    broadcaster = WSBroadcaster(bus)
    sent: list[str] = []
    closed: list[tuple[int, str]] = []

    class FakeWS:
        async def send_text(self, data: str):
            sent.append(data)

        async def close(self, code: int = 1000, reason: str = ""):
            closed.append((code, reason))

    ws = FakeWS()
    broadcaster._register_initializing(ws)
    client = broadcaster._clients[ws]
    for idx in range(_CLIENT_QUEUE_MAX + 15):
        client.queue.put_nowait(f'{{"n":{idx}}}')

    await broadcaster._finish_initialization(ws)
    # 排空前再进一条事件不得触发 1013
    await broadcaster._on_event(
        SimpleNamespace(type=EventType.CRAWL_PROGRESS, as_dict=lambda: {"type": "crawl_progress"})
    )
    assert closed == []
    await asyncio.wait_for(client.queue.join(), timeout=2.0)
    assert len(sent) == _CLIENT_QUEUE_MAX + 16
    assert client.limit == _CLIENT_QUEUE_MAX
    await broadcaster.aclose()


@pytest.mark.asyncio
async def test_ws_graceful_1001_close_still_fires_after_bg_manager_shutdown():
    """P1 #7: bg_manager.shutdown() 先取消 ws-sender 后，broadcaster.aclose() 仍必须下发 1001 关闭帧。"""
    from magnet_harvester.utils.bg_tasks import BGTaskManager

    bus = MessageBus()
    bg = BGTaskManager()
    broadcaster = WSBroadcaster(bus, task_manager=bg)
    closed: list[tuple[int, str]] = []

    class FakeWS:
        async def send_text(self, data: str):
            pass

        async def close(self, code: int = 1000, reason: str = ""):
            closed.append((code, reason))

    ws = FakeWS()
    broadcaster.add(ws)
    await asyncio.sleep(0)
    await bg.shutdown()
    await broadcaster.aclose()
    assert closed == [(1001, "server shutting down")]


def test_error_category_strips_package_prefix():
    """P1 #9: magnet_harvester.* logger 必须按子模块正确归类而非全部落入 CRAWLER。"""
    assert _category_from_logger_name("magnet_harvester.store") == ErrorCategory.STORAGE
    assert _category_from_logger_name("magnet_harvester.jobs") == ErrorCategory.STORAGE
    assert _category_from_logger_name("magnet_harvester.aria2_client") == ErrorCategory.NETWORK
    assert (
        _category_from_logger_name("magnet_harvester.classifier.rule") == ErrorCategory.CLASSIFIER
    )
    assert _category_from_logger_name("magnet_harvester.config") == ErrorCategory.CONFIG
    assert _category_from_logger_name("magnet_harvester.magnet_parser") == ErrorCategory.CRAWLER


def test_site_auth_cookie_parser_handles_reserved_names_and_brackets():
    """P2 #12: Cookie 串含 version/path/[/" 时不得静默截断后续有效 Cookie。"""
    parsed = _parse_cookie_string('version=1; sid=123; bad[0]=1; q="abc"; token=xyz', "example.com")
    names = {c["name"]: c["value"] for c in parsed}
    assert names["sid"] == "123"
    assert names["token"] == "xyz"
    assert names["version"] == "1"


@pytest.mark.asyncio
async def test_tracker_singleflight_per_slot_waiter_isolation():
    """P2 #13: 第一轮取消中的 waiter 退出时不得干扰新起的第二轮 singleflight 计数。"""
    svc = TrackerService(cache_path=None)
    call_num = 0
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    second_cancelled = False

    async def fake_fetch_sources():
        nonlocal call_num, second_cancelled
        call_num += 1
        if call_num == 1:
            first_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)
                raise
        second_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            second_cancelled = True
            raise
        return [], None

    svc._fetch_sources = fake_fetch_sources  # type: ignore[method-assign]

    t1 = asyncio.create_task(svc._fetch_sources_singleflight())
    await first_started.wait()
    t1.cancel()
    await asyncio.sleep(0.01)

    t2 = asyncio.create_task(svc._fetch_sources_singleflight())
    await second_started.wait()
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert second_cancelled is True


@pytest.mark.asyncio
async def test_url_admission_timeout_and_aria2_case_insensitive_bindings(tmp_path: Path):
    """P2 #14: DNS TimeoutError 转为 URLValidationError；aria2 绑定按小写匹配大写 active_hashes。"""

    async def slow_resolver(host: str, port: int):
        raise TimeoutError("dns timed out")

    admission = CrawlTargetAdmission(resolver=slow_resolver)
    with pytest.raises(URLValidationError):
        await admission.admit("https://example.com/page")

    db = SQLiteDatabase(tmp_path / "bindings.db")
    cfg = Aria2Config(rpc_url="http://127.0.0.1:6800/jsonrpc", secret="s")
    client = Aria2BridgeClient(cfg, db=db)
    await client._ensure_schema()
    await client._write_query(
        "INSERT INTO aria2_bindings(endpoint, hash, gid, complete) VALUES (:ep, :h, :g, 2)",
        {"ep": cfg.rpc_url, "h": HASH_A.lower(), "g": "0123456789abcdef"},
    )
    rows = await client._load_poll_bindings({HASH_A})
    assert len(rows) == 1
    assert rows[0][0] == HASH_A.lower()
    await client.close()
    await db.dispose()


@pytest.mark.asyncio
async def test_store_perf_union_all_stats_cache_external_write_and_owns_db(tmp_path: Path):
    """Perf #1-#3 & P2 #11/#14: 多状态 UNION ALL、stats 未分类、外部写失效缓存、order 校验与 _owns_db。"""
    db_path = tmp_path / "perf.db"
    shared_db = SQLiteDatabase(db_path)
    store = SQLiteItemStore(db_path, db=shared_db)

    t0 = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
    await store.add_many(
        [
            _item(HASH_A, name="A", category=None, status=TaskStatus.queued, created_at=t0),
            _item(
                HASH_B,
                name="B",
                category="",
                status=TaskStatus.downloading,
                created_at=t0 + timedelta(seconds=10),
            ),
            _item(
                HASH_C,
                name="C",
                category="电影",
                status=TaskStatus.pending,
                created_at=t0 + timedelta(seconds=20),
            ),
        ]
    )

    # 非法 order 即使无 cursor 也立即拒绝
    with pytest.raises(ValueError):
        await store.query_items_page(order="bogus")

    # 多状态 active + newest 走 UNION ALL 复合索引，返回精确倒序与游标
    total, page1, cur1, counts = await store.query_items_page(
        status_bucket="active", order="newest", limit=1
    )
    assert total == 2
    assert [it.hash for it in page1] == [HASH_B]
    assert cur1 is not None
    assert counts["active"] == 2
    total2, page2, cur2, _ = await store.query_items_page(
        status_bucket="active", order="newest", limit=1, cursor=cur1
    )
    assert total2 == 2
    assert [it.hash for it in page2] == [HASH_A]
    assert cur2 is None

    # stats() 正确合并 NULL 和 "" 到 未分类
    st = await store.stats()
    assert st.by_category["未分类"] == 2
    assert st.by_category["电影"] == 1

    # query_filtered_hashes include_total=False 跳过 COUNT(*) 仍正确翻页
    t_skip, hashes, nxt = await store.query_filtered_hashes(limit=2, include_total=False)
    assert t_skip == 0
    assert len(hashes) == 2
    assert nxt == hashes[-1]

    # 外部独立 SQLite 连接写入时，PRAGMA data_version 立即失效 by_status 缓存
    with sqlite3.connect(db_path) as raw:
        raw.execute("UPDATE magnet_items SET status = 'success' WHERE hash = ?", (HASH_C,))
        raw.commit()
    st_after = await store.stats()
    assert st_after.by_status.get("success") == 1

    # 非拥有者 store.dispose() 不得销毁共享 db
    await store.dispose()
    assert await store.count() == 3
    await shared_db.dispose()


@pytest.mark.asyncio
async def test_ingest_preserves_submission_unknown_and_fatal_receipts(tmp_path: Path):
    """P1 #8: 重试历史 submission_unknown=True 任务遇单条下载失败不清除标志；fatal 保留已确认回执。"""
    from tests.test_ingest_auto_download import build_auto
    from tests.test_ingest_service import HEX, ROOT_URL, RecordingCrawler, found_event

    class CrashAfterFirstCrawler(RecordingCrawler):
        async def crawl(self, url, depth=1):
            yield found_event(HEX, "First")
            raise RuntimeError("boom after first")

    service, _, jobs, downloader, manager = build_auto(tmp_path, crawler=CrashAfterFirstCrawler([]))
    try:
        created = await service.ingest_url(ROOT_URL, auto_start=False)
        await service._run_job(created["job_id"])
        job = await jobs.get(created["job_id"])
        assert job is not None
        assert job.status == "error"
        assert job.submission_unknown is True
        assert job.submitted_hashes == [HEX]

        # 再次运行该 job，模拟单条下载失败（fatal == ""），历史 submission_unknown=True 必须保留
        downloader.success = False
        service._crawler = RecordingCrawler([found_event(HASH_B, "Second")])
        await jobs.update(created["job_id"], status="queued")
        await service._run_job(created["job_id"])
        job2 = await jobs.get(created["job_id"])
        assert job2 is not None
        assert job2.status == "error"
        assert job2.submission_unknown is True
    finally:
        await service.shutdown()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_cross_review_detail_url_port_and_null_timestamp_migration(tmp_path: Path):
    """跨模型盲审回归：非法端口 detail_url 必须净化为 None；老库 NULL 时间戳升级后 newest 翻页不丢行。"""
    db_path = tmp_path / "cross_review.db"
    with sqlite3.connect(db_path) as raw:
        raw.execute(
            """
            CREATE TABLE magnet_items (
                hash TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                magnet TEXT NOT NULL,
                size TEXT,
                source_url TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                category TEXT,
                save_path TEXT,
                status TEXT DEFAULT 'pending',
                progress REAL DEFAULT 0.0,
                torrent_state TEXT,
                error_msg TEXT,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        raw.execute(
            "INSERT INTO magnet_items(hash, name, magnet, detail_url, created_at, updated_at) "
            "VALUES (?, 'BadPort', ?, 'http://a:99999/x', '2026-12-26T00:00:10+00:00', '2026-12-26T00:00:10+00:00')",
            (HASH_A, f"magnet:?xt=urn:btih:{HASH_A}"),
        )
        raw.execute(
            "INSERT INTO magnet_items(hash, name, magnet, created_at, updated_at) "
            "VALUES (?, 'NullTime', ?, NULL, NULL)",
            (HASH_B, f"magnet:?xt=urn:btih:{HASH_B}"),
        )
        raw.commit()

    store = SQLiteItemStore(db_path)
    try:
        item_a = await store.get(HASH_A)
        assert item_a is not None
        assert item_a.detail_url is None

        seen: list[str] = []
        cursor = None
        for _ in range(5):
            total, page, cursor, _ = await store.query_items_page(
                order="newest", limit=1, cursor=cursor
            )
            assert total == 2
            seen.extend(it.hash for it in page)
            if not cursor:
                break
        assert seen == [HASH_A, HASH_B]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_site_walker_fetch_many_propagates_worker_exception_without_hang():
    """跨模型盲审回归：_fetch_many 工作协程遇未捕获异常立即向上抛，绝不阻塞 results.get()。"""
    from magnet_harvester.config import CrawlerConfig
    from magnet_harvester.site_walker import MagnetPageWalker

    class ExplodingFetcher:
        async def fetch(self, url: str, **kwargs):
            raise RuntimeError("unexpected fetch crash")

    class AllowAllAdmission:
        async def admit(self, url: str) -> str:
            return url

    walker = MagnetPageWalker(
        root_url="https://example.com/",
        depth=1,
        config=CrawlerConfig(per_host_concurrency=2),
        fetcher=ExplodingFetcher(),  # type: ignore[arg-type]
        admission=AllowAllAdmission(),
    )

    async def consume():
        return [p async for p in walker._fetch_many(["https://example.com/detail/1"])]

    with pytest.raises(RuntimeError, match="unexpected fetch crash"):
        await asyncio.wait_for(consume(), timeout=2.0)
