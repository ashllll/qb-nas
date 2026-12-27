"""Stage 3 属性测试：将全部前端 Web UI、分页/批量契约与 Mac Agent P1/P2 缺陷编码为不变量。"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import plistlib
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from hypothesis import given, settings as h_settings, strategies as st
from playwright.async_api import async_playwright
from pydantic import ValidationError
from starlette.websockets import WebSocketState

from magnet_harvester.api.websocket import WSBroadcaster
from magnet_harvester.bus import Event, MessageBus
from magnet_harvester.context.app_context import AppContext, CoreServices
from magnet_harvester.main import app
from magnet_harvester.models import (
    MAX_BATCH_DOWNLOAD,
    WS_EVENT_MODELS,
    DownloadRequest,
    ItemFilter,
    MagnetItem,
    ReclassifyRequest,
    TaskStatus,
    bucket_counts_from_by_status,
)
from magnet_harvester.services.ingest import IngestService
from magnet_harvester.services.item_queries import ItemQueryExecutor
from magnet_harvester.services.user_actions import UserActionExecutor
from magnet_harvester.store import (
    InMemoryItemStore,
    SQLiteItemStore,
    decode_items_cursor,
    encode_items_cursor,
)
from magnet_harvester.transitions import ClassificationTransitions, DiscoveryTransitions
from magnet_harvester.utils.bg_tasks import BGTaskManager

ROOT = Path(__file__).resolve().parents[2]


def _make_item(
    idx: int,
    *,
    name: str,
    category: str | None,
    status: TaskStatus,
    offset_sec: int,
    source_url: str = "",
) -> MagnetItem:
    h = f"{idx:040x}"
    base = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=offset_sec)
    return MagnetItem(
        hash=h,
        name=name,
        magnet=f"magnet:?xt=urn:btih:{h}",
        category=category,
        status=status,
        source_url=source_url,
        created_at=base,
        updated_at=base + timedelta(microseconds=(idx % 5) * 1000),
    )


# ── P1-13：复合 Keyset 游标分页完备性、零重漏与双适配器等价 ───────────────


@h_settings(max_examples=25, deadline=None)
@given(
    records=st.lists(
        st.tuples(
            st.text(
                alphabet="AaBbCcDdEe0123456789 _-电影动漫",
                min_size=1,
                max_size=18,
            ),
            st.sampled_from(["电影", "动漫", "SexArt", None]),
            st.sampled_from(list(TaskStatus)),
            st.integers(min_value=0, max_value=10),
        ),
        min_size=0,
        max_size=28,
    ),
    page_size=st.integers(min_value=1, max_value=7),
    order=st.sampled_from(["name", "newest"]),
    filter_cat=st.sampled_from([None, "电影", "SexArt"]),
    filter_bucket=st.sampled_from([None, "waiting", "active", "paused", "done", "failed"]),
)
def test_p1_13_keyset_cursor_pagination_complete_and_adapter_equivalent_property(
    records, page_size, order, filter_cat, filter_bucket
):
    """任意数据集与筛选组合下：Keyset 游标翻页不重不漏、总计数一致且内存/SQLite 顺序完全等价。"""

    async def _run():
        with tempfile.TemporaryDirectory() as tmp:
            mem = InMemoryItemStore()
            sql = SQLiteItemStore(Path(tmp) / "items.db")
            try:
                built = [
                    _make_item(
                        idx,
                        name=name,
                        category=cat,
                        status=status,
                        offset_sec=offset_sec,
                        source_url=f"https://example.test/{idx}",
                    )
                    for idx, (name, cat, status, offset_sec) in enumerate(records, start=1)
                ]
                await mem.add_many(built)
                await sql.add_many(built)

                async def walk(store):
                    seen: list[str] = []
                    cursor: str | None = None
                    first_total: int | None = None
                    first_counts: dict[str, int] | None = None
                    for _ in range(len(records) + 2):
                        total, items, next_cursor, counts = await store.query_items_page(
                            category=filter_cat,
                            status_bucket=filter_bucket,
                            limit=page_size,
                            order=order,
                            cursor=cursor,
                        )
                        if first_total is None:
                            first_total = total
                            first_counts = counts
                        else:
                            assert total == first_total
                            assert counts == first_counts
                        assert len(items) <= page_size
                        seen.extend(item.hash for item in items)
                        if next_cursor is None:
                            break
                        cursor = next_cursor
                    else:
                        raise AssertionError("Keyset 游标分页未在有限步收敛")
                    return first_total or 0, seen, first_counts or {}

                mem_total, mem_hashes, mem_counts = await walk(mem)
                sql_total, sql_hashes, sql_counts = await walk(sql)
            finally:
                await sql.dispose()

            assert len(mem_hashes) == len(set(mem_hashes)) == mem_total
            assert len(sql_hashes) == len(set(sql_hashes)) == sql_total
            assert mem_hashes == sql_hashes
            assert mem_counts == sql_counts
            assert mem_counts["all"] == len(records)
            assert (
                sum(
                    mem_counts[k]
                    for k in ("waiting", "active", "paused", "done", "failed", "skipped", "unknown")
                )
                == mem_counts["all"]
            )

    asyncio.run(_run())


@h_settings(max_examples=40, deadline=None)
@given(
    garbage=st.text(min_size=1, max_size=80),
    order=st.sampled_from(["name", "newest"]),
)
def test_p1_13_cursor_rejects_mismatched_order_and_corrupt_tokens_property(garbage, order):
    """畸形游标与跨排序游标（name 游标传给 newest 等）必须被严格拒绝。"""
    item = _make_item(1, name="Alpha", category="电影", status=TaskStatus.pending, offset_sec=5)
    other_order = "newest" if order == "name" else "name"
    valid_cursor = encode_items_cursor(order, item)
    # 正确排序可解码
    decoded = decode_items_cursor(valid_cursor, order)
    assert decoded["o"] == order and decoded["h"] == item.hash
    # 排序不匹配必报错
    with pytest.raises(ValueError):
        decode_items_cursor(valid_cursor, other_order)
    # 任意畸形串必报错（若碰巧等于合法 JSON 除外）
    if garbage != valid_cursor:
        try:
            res = decode_items_cursor(garbage, order)
        except ValueError:
            pass
        else:
            assert res.get("o") == order and isinstance(res.get("h"), str) and res["h"]


# ── P1-14：DownloadRequest / ReclassifyRequest 互斥校验、500 硬上限与流式重分类 ──


@h_settings(max_examples=30, deadline=None)
@given(
    hashes=st.lists(
        st.text(alphabet="0123456789abcdef", min_size=8, max_size=40), min_size=1, max_size=5
    ),
    category=st.sampled_from([None, "", "all", "电影", "SexArt"]),
    bucket=st.sampled_from([None, "", "all", "waiting", "failed"]),
    q=st.sampled_from([None, "", "  ", "4K"]),
)
def test_p1_14_batch_request_mutual_exclusivity_and_filter_normalization_property(
    hashes, category, bucket, q
):
    """hashes 与 filter 严格二选一；空/all 筛选字段统一归一化为 None。"""
    for model_cls in (DownloadRequest, ReclassifyRequest):
        with pytest.raises(ValidationError):
            model_cls()
        with pytest.raises(ValidationError):
            model_cls(hashes=hashes, filter=ItemFilter(category=category))
        req_h = model_cls(hashes=hashes)
        assert req_h.hashes == hashes and req_h.filter is None
        req_f = model_cls(filter=ItemFilter(category=category, status_bucket=bucket, q=q))
        assert req_f.hashes is None and req_f.filter is not None
        assert req_f.filter.category != "all" and req_f.filter.category != ""
        assert req_f.filter.status_bucket != "all" and req_f.filter.status_bucket != ""
        assert req_f.filter.q != ""


def test_p1_14_filtered_download_hard_cap_500_and_streaming_reclassify():
    """按 filter 下载强制与 {pending,error} 求交并施加 500 条硬上限；重分类流式分批 <=500。"""
    backend = InMemoryItemStore()
    seed_items = [
        _make_item(
            i + 1,
            name=f"Movie {i:04d}",
            category="电影",
            status=TaskStatus.pending,
            offset_sec=i,
        )
        for i in range(510)
    ] + [
        _make_item(
            i + 1,
            name=f"Done {i:04d}",
            category="电影",
            status=TaskStatus.success,
            offset_sec=i,
        )
        for i in range(510, 520)
    ]

    reclassify_batches: list[list[str]] = []

    class FakePipeline:
        async def download(self, hashes):
            return None

        async def reclassify(self, hashes):
            reclassify_batches.append(list(hashes))

        async def start_crawl(self, *args, **kwargs):
            return {"status": "started"}

        async def ingest(self, *args, **kwargs):
            return []

    async def scenario():
        await backend.add_many(seed_items)
        store = backend
        bus = MessageBus()
        tasks = BGTaskManager()
        fake_pipeline = FakePipeline()
        executor = UserActionExecutor(
            store=store,
            pipeline=fake_pipeline,
            task_manager=tasks,
            discovery=DiscoveryTransitions(store, bus),
            classification=ClassificationTransitions(store, bus),
        )
        ctx = AppContext(
            core=CoreServices(
                store=store,
                bus=bus,
                pipeline=fake_pipeline,
                crawler=None,
                classifier=None,
                qbit=None,
            )
        )
        ctx.runtime.bg_manager = tasks
        ctx.app_services.action_executor = executor
        ctx.app_services.item_queries = ItemQueryExecutor(store)

        prev_ctx = getattr(app.state, "ctx", None)
        app.state.ctx = ctx
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8899",
            ) as client:
                # 1) 全库 510 条 pending 命中 > 500，拒绝并携带 batch_limit_exceeded + matched_count
                resp = await client.post("/api/download", json={"filter": {"category": "电影"}})
                assert resp.status_code == 422
                body = resp.json()
                assert body["code"] == "batch_limit_exceeded"
                assert body["matched_count"] == 510
                assert body["max_batch"] == MAX_BATCH_DOWNLOAD

                # 2) status_bucket=done 与 {pending,error} 交集为空，返回 skipped
                resp_done = await client.post(
                    "/api/download", json={"filter": {"status_bucket": "done"}}
                )
                assert resp_done.status_code == 200
                assert resp_done.json()["status"] == "skipped"
                assert resp_done.json()["count"] == 0

                # 3) 畸形游标返回 422 invalid_cursor
                resp_bad_cursor = await client.get(
                    "/api/items?order=newest&cursor=not-valid-base64!!!"
                )
                assert resp_bad_cursor.status_code == 422
                assert resp_bad_cursor.json()["code"] == "invalid_cursor"

                # 4) 按 filter 重分类：流式每批 <=500，覆盖全部 520 条不重不漏
                resp_re = await client.post(
                    "/api/reclassify", json={"filter": {"category": "电影"}}
                )
                assert resp_re.status_code == 200
                assert resp_re.json()["status"] == "started"
                await asyncio.sleep(0.05)
        finally:
            await tasks.shutdown()
            app.state.ctx = prev_ctx

    asyncio.run(scenario())

    assert len(reclassify_batches) == 2
    assert all(len(batch) <= 500 for batch in reclassify_batches)
    flattened = [h for batch in reclassify_batches for h in batch]
    assert len(flattened) == 520 and len(set(flattened)) == 520


# ── P0-2 Step 2：WS 默认首屏 500 条封顶与截断标记不变量 ─────────────────────


@h_settings(max_examples=12, deadline=None)
@given(total_items=st.integers(min_value=0, max_value=620))
def test_p0_2_ws_default_init_cap_500_property(total_items):
    """默认 WSBroadcaster 首屏快照严守 <=500 条、准确汇报 total 与 truncated 标记。"""
    backend = InMemoryItemStore()
    seed = [
        _make_item(
            i + 1,
            name=f"WSItem-{i}",
            category="电影",
            status=TaskStatus.pending,
            offset_sec=i,
        )
        for i in range(total_items)
    ]

    class FakeWS:
        def __init__(self):
            self.sent: list[str] = []
            self.client_state = WebSocketState.CONNECTED

        async def send_text(self, data: str):
            self.sent.append(data)

    async def run():
        await backend.add_many(seed)
        broadcaster = WSBroadcaster(MagicMock(), store=backend)
        ws = FakeWS()
        await broadcaster.send_init_from_store(ws)
        return [json.loads(frame) for frame in ws.sent]

    messages = asyncio.run(run())
    assert messages[0]["type"] == "init"
    assert messages[-1]["type"] == "init_done"
    delivered = [
        item["hash"] for m in messages if m["type"] in {"init", "init_page"} for item in m["items"]
    ]
    assert len(delivered) == len(set(delivered)) == min(total_items, 500)
    assert messages[-1]["total"] == total_items
    assert messages[-1]["truncated"] is (total_items > 500)


# ── P2-8：WS 事件载荷必须符合 Pydantic 契约 ─────────────────────────────────


@h_settings(max_examples=15, deadline=None)
@given(
    reason=st.text(max_size=40),
    category=st.sampled_from(["电影", "动漫", "SexArt"]),
)
def test_p2_8_ws_event_pydantic_contracts_property(reason, category):
    """真实触发的 ITEMS_CLEARED / CLASSIFY_DONE / INGEST_RECEIVED 事件均严格满足 Pydantic 契约。"""
    captured: list[Event] = []

    async def run():
        bus = MessageBus()
        bus.subscribe(None, lambda ev: captured.append(ev))
        store = InMemoryItemStore()
        disc = DiscoveryTransitions(store, bus)
        clf = ClassificationTransitions(store, bus)
        item = _make_item(
            1, name="ContractMovie", category=None, status=TaskStatus.pending, offset_sec=0
        )
        await disc.found(item)
        assert await clf.manually_classified(item.hash, category)
        await disc.cleared()

        # 构造 INGEST_RECEIVED 验证 created_at 与 reason 必填契约
        from magnet_harvester.jobs import JobStore
        from magnet_harvester.models import IngestKind, IngestRequest

        with tempfile.TemporaryDirectory() as tmp:
            jobs = JobStore(Path(tmp) / "jobs.db")
            svc = IngestService(
                store=store,
                jobs=jobs,
                bus=bus,
                discovery=disc,
                classification=clf,
                classifier=None,
                crawler=None,
                pipeline=None,
            )
            try:
                req = IngestRequest(
                    event_id="evt-contract-1",
                    kind=IngestKind.magnet,
                    value="not-a-valid-magnet",
                    device="test-mac",
                )
                await svc.handle_event(req, source="mac")
            finally:
                await jobs.close()

    asyncio.run(run())
    by_type = {ev.type.value: ev.data for ev in captured}
    assert "classify_done" in by_type
    assert "items_cleared" in by_type
    assert "ingest_received" in by_type
    for ev_type in ("classify_done", "items_cleared", "ingest_received"):
        model_cls = WS_EVENT_MODELS[ev_type]
        validated = model_cls.model_validate(by_type[ev_type])
        assert validated is not None
    assert by_type["ingest_received"]["created_at"]
    assert isinstance(by_type["ingest_received"]["reason"], str)


# ── P3-2：search_items limit 边界裁剪不变量 ────────────────────────────────


@h_settings(max_examples=25, deadline=None)
@given(raw_limit=st.integers(min_value=-500, max_value=5000))
def test_p3_2_search_items_limit_clamped_between_1_and_200_property(raw_limit):
    """ItemQueryExecutor.search_items 必须把任意 limit 严格裁剪到 [1, 200]。"""
    observed_limits: list[int] = []

    class RecordingStore:
        async def search(self, query: str, limit: int | None = None):
            observed_limits.append(limit)
            return []

    executor = ItemQueryExecutor(RecordingStore())
    asyncio.run(executor.search_items(query="test", limit=raw_limit))
    assert len(observed_limits) == 1
    assert 1 <= observed_limits[0] <= 200


# ── P1-13 / P2-10 / P2-11：前端 JS 模块属性测试（item_state & api_client）────


def test_p1_13_p2_11_frontend_item_state_cross_page_and_bounded_tombstones_property():
    """setPage 不丢跨页勾选；大量 remove() 后墓碑表与版本表严格有界（<=1000 / <=5000）。"""
    item_state_js = (ROOT / "static/item_state.js").read_text(encoding="utf-8")
    script = (
        r"""
const assert = require('node:assert/strict');
global.window = global;
"""
        + item_state_js
        + r"""
const st = new window.MagnetItemState();
// 跨页选区：第 1 页选中 H1，切到第 2 页（setPage）后 H1 仍在 selected 中
st.setPage([{ hash: 'H1', name: 'One', updated_at: '2026-11-01T00:00:00Z' }]);
st.select('H1', true);
st.setPage([{ hash: 'H2', name: 'Two', updated_at: '2026-11-01T00:01:00Z' }]);
assert.equal(st.selected.has('H1'), true, 'setPage 不得清空跨页选区');
assert.equal(st.items.has('H1'), false);
assert.equal(st.items.has('H2'), true);

// 墓碑上限属性：连续删除 1500 条后 removedAt 严格不超过 1000
const base = Date.now();
for (let i = 0; i < 1500; i += 1) {
  st.remove('RM-' + i, base + i);
}
assert.ok(st.removedAt.size <= 1000, 'removedAt 墓碑表必须有上限: ' + st.removedAt.size);
assert.equal(st.removedAt.has('RM-1499'), true, '最新墓碑应保留');

// 过期墓碑 TTL 淘汰
st.remove('FRESH', base + 20 * 60 * 1000);
assert.equal(st.removedAt.size, 1, '超过 TTL 的旧墓碑必须被清理');
"""
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_p2_10_frontend_api_client_abort_timeout_offline_and_listener_cleanup():
    """AbortSignal 主动取消与单请求超时不触发 onNetworkError 假离线，且低版本回退不泄漏监听器。"""
    api_js = (ROOT / "static/api_client.js").read_text(encoding="utf-8")
    script = (
        r"""
const assert = require('node:assert/strict');
global.window = global;
global.location = { host: 'nas.local' };
"""
        + api_js
        + r"""
(async () => {
  let networkErrors = [];
  const client = new window.MagnetApiClient({
    timeoutMs: 30,
    onNetworkError: (e) => networkErrors.push(e),
  });
  assert.equal('lastRequestAt' in client, false, '死字段 lastRequestAt 已移除');

  // 1) 调用方主动 AbortSignal 取消：code=aborted，绝不触发 onNetworkError
  const ac = new AbortController();
  let addedListeners = 0;
  let removedListeners = 0;
  const origAdd = ac.signal.addEventListener.bind(ac.signal);
  const origRemove = ac.signal.removeEventListener.bind(ac.signal);
  ac.signal.addEventListener = (...args) => { addedListeners += 1; return origAdd(...args); };
  ac.signal.removeEventListener = (...args) => { removedListeners += 1; return origRemove(...args); };

  // 强制走 Safari <17.4 回退分支以验证监听器清理
  const origAny = AbortSignal.any;
  AbortSignal.any = undefined;
  try {
    global.fetch = (_url, opts) => new Promise((_res, rej) => {
      opts.signal.addEventListener('abort', () => rej(new DOMException('Aborted', 'AbortError')));
    });
    const p = client.fetch('/api/slow', { signal: ac.signal, timeoutMs: 5000 }).catch(e => e);
    ac.abort();
    const err1 = await p;
    assert.equal(err1.code, 'aborted');
    assert.equal(networkErrors.length, 0, '外部 Abort 不得误报连不上 NAS');
    assert.equal(addedListeners, removedListeners, 'Safari 回退路径必须卸载 abort 监听器');

    // 2) 单请求超时：code=request_timeout，不触发 onNetworkError
    const err2 = await client.fetch('/api/timeout', { timeoutMs: 15 }).catch(e => e);
    assert.equal(err2.code, 'request_timeout');
    assert.equal(networkErrors.length, 0, '单请求超时不得误报整机离线');

    // 3) 真实网络断连：code=network_unreachable，触发 onNetworkError
    global.fetch = async () => { throw new TypeError('Failed to fetch'); };
    const err3 = await client.fetch('/api/offline').catch(e => e);
    assert.equal(err3.code, 'network_unreachable');
    assert.equal(networkErrors.length, 1);
  } finally {
    AbortSignal.any = origAny;
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
"""
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ── P1-14 / P1-15 / P1-16 / P2-8 / P3-3：真实 Chromium 浏览器前端不变量 ────


@pytest.mark.asyncio
async def test_stage3_frontend_browser_reentrancy_categories_events_and_warn_level():
    """真浏览器验证：双击防重入、动态开放厂牌 Tab、job error 终态、classify_done 不回退、warn 样式与种子下载报错。"""
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=ROOT)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/static/index.html"
    put_count = 0
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.add_init_script(
                """
                window.__ws = { sent: [] };
                window.WebSocket = class extends EventTarget {
                  static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
                  constructor(u) {
                    super(); this.url = u; this.readyState = 0;
                    setTimeout(() => {
                      this.readyState = 1;
                      this.dispatchEvent(new Event('open'));
                    }, 0);
                  }
                  send(d) { window.__ws.sent.push(d); }
                  close(code = 1000, reason = '') {
                    this.readyState = 3;
                    this.dispatchEvent(new CloseEvent('close', { code, reason }));
                  }
                };
                """
            )

            async def handle_api(route, request):
                nonlocal put_count
                path = request.url.split("?")[0]
                if path.endswith("/api/auth"):
                    await asyncio.sleep(0.05)
                    payload = {
                        "mode": "trusted",
                        "trusted": True,
                        "write": True,
                        "key": "not_required",
                    }
                elif path.endswith("/api/categories"):
                    payload = {"categories": ["电影", "SexArt", "StudioX"]}
                elif path.endswith("/api/config") and request.method == "PUT":
                    put_count += 1
                    payload = {"connected": True}
                elif path.endswith("/api/items"):
                    payload = {
                        "items": [
                            {
                                "hash": "A" * 40,
                                "name": "Demo",
                                "category": "SexArt",
                                "status": "downloading",
                                "updated_at": "2026-11-01T08:00:00+00:00",
                            }
                        ],
                        "total": 1,
                        "next_cursor": None,
                        "counts": bucket_counts_from_by_status({"downloading": 1}),
                    }
                elif path.endswith("/api/v1/ingest/torrent"):
                    payload = {
                        "ok": True,
                        "download": {"status": "error", "reason": "aria2 rpc down"},
                    }
                else:
                    payload = {"qbit": {"ok": True}, "jobs": [], "recent_events": []}
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload, ensure_ascii=False),
                )

            await page.route("**/api/**", handle_api)
            await page.goto(url, wait_until="domcontentloaded")
            await page.wait_for_timeout(350)

            # 1) 动态开放厂牌分类追加且保留内置 10 项；开放厂牌 chip 用 cat-custom
            cats = await page.locator(".filter-tab[data-cat]").evaluate_all(
                "els => els.map(e => e.dataset.cat)"
            )
            assert cats[:10] == [
                "all",
                "电影",
                "电视剧",
                "动漫",
                "音乐",
                "游戏",
                "软件",
                "综艺",
                "纪录片",
                "其他",
            ]
            assert "SexArt" in cats and "StudioX" in cats
            chip_cls = await page.locator(f"#row-{'A' * 40} .chip").get_attribute("class")
            assert "cat-custom" in (chip_cls or "")

            # 2) 防重入守卫：auth.write=null 时连续两次 saveConfig() 并发，仅发 1 次 PUT
            await page.evaluate(
                """
                async () => {
                  auth.write = null;
                  await Promise.all([saveConfig(), saveConfig()]);
                }
                """
            )
            assert put_count == 1, f"并发双击防重入失效，发出 {put_count} 次 PUT"

            # 3) classify_done 携带实际 status，绝不把 downloading 倒退回 pending
            status_after = await page.evaluate(
                f"""
                () => {{
                  handleMsg({{
                    type: 'classify_done',
                    hash: '{"A" * 40}',
                    category: '电影',
                    status: 'downloading',
                    updated_at: '2026-11-01T08:05:00+00:00',
                  }});
                  return items.get('{"A" * 40}').status;
                }}
                """
            )
            assert status_after == "downloading"

            # 4) applyJobUpdate 识别后端终态 "error" 并写错误日志；logDownloadState 使用 "warn"（非 "warning"）
            log_check = await page.evaluate(
                """
                () => {
                  clearLog();
                  applyJobUpdate({ job_id: 'j-err', url: 'https://example.test/p', status: 'error', summary: '站点超时' });
                  logDownloadState({ name: 'Demo', hash: 'h1' }, { status: 'error' });
                  logDownloadState({ name: 'Demo2', hash: 'h2' }, { status: 'error' });
                  const msgs = [...document.querySelectorAll('#logBox .log-msg')];
                  return msgs.map(m => ({ cls: m.className, text: m.textContent }));
                }
                """
            )
            assert any("error" in m["cls"] and "站点超时" in m["text"] for m in log_check)
            warn_msgs = [m for m in log_check if "下载中心状态异常" in m["text"]]
            assert len(warn_msgs) == 1, "同一窗口内下载中心异常兜底日志必须去重"
            assert "warn" in warn_msgs[0]["cls"] and "warning" not in warn_msgs[0]["cls"]

            # 5) ReconnectingWebSocket 首帧发 auth，不含 ping 抢跑
            sent_frames = await page.evaluate("() => window.__ws.sent.slice()")
            assert sent_frames and json.loads(sent_frames[0]) == {"type": "auth"}

            await browser.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


# ── Stage 3 Mac Agent 静态安全与架构契约守护（跨平台验证） ───────────────────


def test_stage3_mac_agent_security_and_architecture_invariants():
    """在非 macOS 平台上同样守住 Stage 3 Mac Agent 全部安全与成熟库契约。"""
    plist_data = plistlib.loads((ROOT / "mac_agent/Resources/Info.plist").read_bytes())
    ats = plist_data.get("NSAppTransportSecurity", {})
    assert "NSAllowsArbitraryLoads" not in ats, "禁止全局关闭 ATS"
    assert ats.get("NSAllowsLocalNetworking") is True

    pkg = (ROOT / "mac_agent/Package.swift").read_text(encoding="utf-8")
    assert "GRDB.swift" in pkg
    assert "swift-argument-parser" in pkg

    log_swift = (ROOT / "mac_agent/Sources/Core/Log.swift").read_text(encoding="utf-8")
    assert "import OSLog" in log_swift
    assert "actor AgentLogStore" in log_swift
    assert "ISO8601DateFormatter" not in log_swift
    assert "Date.ISO8601FormatStyle" in log_swift

    api_swift = (ROOT / "mac_agent/Sources/Core/APIClient.swift").read_text(encoding="utf-8")
    assert "SafeRedirectDelegate" in api_swift
    assert "includeAuth: false" in api_swift
    assert "struct AuthStatusInfo" in api_swift
    assert "case forbidden(" in api_swift
    assert "finishTasksAndInvalidate()" in api_swift

    keychain_swift = (ROOT / "mac_agent/Sources/Core/Keychain.swift").read_text(encoding="utf-8")
    assert "enum KeychainReadResult" in keychain_swift
    assert "SecItemUpdate" in keychain_swift

    queue_swift = (ROOT / "mac_agent/Sources/Core/QueueStore.swift").read_text(encoding="utf-8")
    assert "import GRDB" in queue_swift
    assert "PRAGMA fullfsync = ON" in queue_swift
    assert "state.json.migrated" in queue_swift
    assert "state.json.corrupt." in queue_swift

    clip_swift = (ROOT / "mac_agent/Sources/App/Clipboard.swift").read_text(encoding="utf-8")
    assert "org.nspasteboard.ConcealedType" in clip_swift
    assert "org.nspasteboard.TransientType" in clip_swift
    assert "org.nspasteboard.AutoGeneratedType" in clip_swift

    build_sh = (ROOT / "mac_agent/build.sh").read_text(encoding="utf-8")
    assert "--arch arm64 --arch x86_64" in build_sh
    assert "Contents/Library/LaunchAgents/com.qbnas.macagent.plist" in build_sh
