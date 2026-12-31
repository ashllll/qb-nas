"""Real-browser smoke tests for the static Web UI module seams."""

from __future__ import annotations

import functools
import http.server
import json
import threading
from pathlib import Path

import pytest
from playwright.async_api import async_playwright, expect


@pytest.fixture(scope="module")
def static_server_url():
    root = Path(__file__).parent.parent
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=root)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/static/index.html"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.asyncio
async def test_frontend_loads_css_and_javascript_as_local_modules(static_server_url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        console_problems: list[str] = []
        page.on(
            "console",
            lambda message: (
                console_problems.append(message.text)
                if message.type in {"error", "warning"}
                else None
            ),
        )
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) {
                super();
                this.url = url;
                this.readyState = 0;
                setTimeout(() => {
                  if (this.readyState !== 0) return;
                  this.readyState = 1;
                  const ev = new Event("open");
                  this.onopen?.(ev);
                  this.dispatchEvent(ev);
                }, 0);
              }
              send() {}
              close(code = 1000, reason = "") {
                this.readyState = 3;
                const ev = typeof CloseEvent === "function"
                  ? new CloseEvent("close", { code, reason })
                  : Object.assign(new Event("close"), { code, reason });
                this.onclose?.(ev);
                this.dispatchEvent(ev);
              }
            };
            """
        )
        await page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        await page.goto(static_server_url, wait_until="domcontentloaded")

        resources = await page.evaluate(
            "() => performance.getEntriesByType('resource').map((entry) => entry.name)"
        )
        assert any(resource.endswith("/static/styles.css") for resource in resources)
        assert any(resource.endswith("/static/api_client.js") for resource in resources)
        assert any(resource.endswith("/static/item_state.js") for resource in resources)
        assert any(resource.endswith("/static/app.js") for resource in resources)
        assert await page.evaluate("() => typeof window.MagnetApiClient") == "function"
        assert await page.evaluate("() => typeof window.MagnetItemState") == "function"
        assert await page.evaluate(
            """
            () => {
              const state = new MagnetItemState();
              state.reset([
                {hash: 'MOVIE', name: 'Movie', category: '电影'},
                {hash: 'MUSIC', name: 'Music', category: '音乐'}
              ]);
              state.setFilter('电影');
              state.selectVisible();
              state.reset([{hash: 'NEW', name: 'New', category: '电影'}]);
              return {
                visible: state.visible().map(item => item.hash),
                selected: [...state.selected]
              };
            }
            """
        ) == {"visible": ["NEW"], "selected": []}
        # 单条删除（item_removed）：条目与勾选一起消失，别的条目不动
        assert await page.evaluate(
            """
            () => {
              const state = new MagnetItemState();
              state.reset([
                {hash: 'DELME', name: 'Delete me'},
                {hash: 'KEEP', name: 'Keep me'}
              ]);
              state.selected.add('DELME');
              const removed = state.remove('DELME');
              return {
                removed,
                hasRemoved: state.items.has('DELME'),
                selected: [...state.selected],
                left: state.visible().map(item => item.hash),
                removeMissing: state.remove('NOPE')
              };
            }
            """
        ) == {
            "removed": True,
            "hasRemoved": False,
            "selected": [],
            "left": ["KEEP"],
            "removeMissing": False,
        }
        assert await page.evaluate(
            """
            () => {
              const state = new MagnetItemState();
              state.reset([{hash: 'X', name: 'Before', updated_at: '2026-01-02T00:00:00Z'}]);
              state.remove('X', Date.parse('2026-01-03T00:00:00Z'));
              const stale = state.upsert({
                hash: 'X', name: 'Stale', updated_at: '2026-01-02T12:00:00Z'
              });
              const fresh = state.upsert({
                hash: 'X', name: 'Fresh', updated_at: '2026-01-04T00:00:00Z'
              });
              return {stale, fresh, name: state.items.get('X')?.name};
            }
            """
        ) == {"stale": False, "fresh": True, "name": "Fresh"}
        assert await page.evaluate("() => typeof window.handleMsg") == "function"
        categories = await page.locator("[data-cat]").evaluate_all(
            "elements => elements.map((element) => element.dataset.cat)"
        )
        assert categories == [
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
        assert await page.locator(".mobile-nav").count() == 1
        assert await page.evaluate("() => typeof window.initIcons") == "function"
        assert all(resource.startswith("http://127.0.0.1:") for resource in resources)
        assert console_problems == []
        await browser.close()


@pytest.mark.asyncio
async def test_frontend_transport_and_item_state_behave_through_browser(static_server_url):
    requests: list[dict] = []

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        console_problems: list[str] = []
        page.on(
            "console",
            lambda message: (
                console_problems.append(message.text)
                if message.type in {"error", "warning"}
                else None
            ),
        )
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) {
                super();
                this.url = url;
                this.readyState = 0;
                setTimeout(() => {
                  if (this.readyState !== 0) return;
                  this.readyState = 1;
                  const ev = new Event("open");
                  this.onopen?.(ev);
                  this.dispatchEvent(ev);
                }, 0);
              }
              send() {}
              close(code = 1000, reason = "") {
                this.readyState = 3;
                const ev = typeof CloseEvent === "function"
                  ? new CloseEvent("close", { code, reason })
                  : Object.assign(new Event("close"), { code, reason });
                this.onclose?.(ev);
                this.dispatchEvent(ev);
              }
            };
            """
        )

        async def handle_api(route, request):
            body = json.loads(request.post_data) if request.post_data else None
            requests.append(
                {
                    "url": request.url,
                    "method": request.method,
                    "headers": request.headers,
                    "body": body,
                }
            )
            if request.url.endswith("/api/error422"):
                await route.fulfill(
                    status=422,
                    content_type="application/json",
                    body=json.dumps({"detail": [{"msg": "Value error, invalid probe"}]}),
                )
                return
            if request.url.endswith("/api/error-text"):
                await route.fulfill(status=503, content_type="text/plain", body="unavailable")
                return
            if (
                request.url.endswith("/api/config")
                and request.method == "PUT"
                and body["aria2_rpc_url"] == "http://unauthorized.test"
            ):
                await route.fulfill(
                    status=401,
                    content_type="application/json",
                    body=json.dumps({"detail": "API key invalid"}),
                )
                return
            if request.url.endswith("/api/auth"):
                payload = {
                    "mode": "trusted",
                    "trusted": True,
                    "write": True,
                    "required": False,
                    "key": "not_required",
                    "reason": "trusted_lan",
                }
            elif request.url.endswith("/api/config") and request.method == "GET":
                payload = {
                    "aria2_rpc_url": "http://bridge.test/jsonrpc",
                    "aria2_save_path": "/vol3/1000/Download",
                }
            elif request.url.endswith("/api/config") and request.method == "PUT":
                payload = {"connected": True}
            elif request.url.endswith("/api/status"):
                payload = {"qbittorrent": "online", "items_count": 0, "tracked_downloads": 0}
            elif request.url.endswith("/api/clipboard"):
                payload = {"running": False, "magnet_count": 0}
            else:
                payload = {}
            await route.fulfill(
                status=200, content_type="application/json", body=json.dumps(payload)
            )

        await page.route("**/api/**", handle_api)
        await page.goto(static_server_url, wait_until="domcontentloaded")
        await page.evaluate("() => new MagnetApiClient().fetch('/api/probe')")

        probe = next(request for request in requests if request["url"].endswith("/api/probe"))
        # N23：浏览器零密钥——客户端不再从任何存储取 key，也不发 X-API-Key。
        assert "x-api-key" not in probe["headers"]
        assert (
            await page.evaluate(
                "() => new MagnetApiClient().fetch('/api/error422').catch(error => error.message)"
            )
            == "参数校验失败：invalid probe"
        )
        assert (
            await page.evaluate(
                "() => new MagnetApiClient().fetch('/api/error-text').catch(error => error.message)"
            )
            == "unavailable"
        )

        await page.locator("#cfgPass").fill("")
        await page.evaluate("() => saveConfig()")
        update = next(
            request
            for request in requests
            if request["url"].endswith("/api/config") and request["method"] == "PUT"
        )
        assert update["body"] == {
            "aria2_rpc_url": "http://bridge.test/jsonrpc",
            "aria2_save_path": "/vol3/1000/Download",
        }
        await page.locator("#cfgPass").fill("new-rpc-secret")
        await page.evaluate("() => saveConfig()")
        updates = [r for r in requests if r["method"] == "PUT"]
        assert updates[-1]["body"]["aria2_secret"] == "new-rpc-secret"
        assert await page.locator("#cfgUser").count() == 0

        await page.locator("#cfgHost").fill("http://unauthorized.test")
        await page.evaluate("() => saveConfig()")
        assert await page.locator("#appWindow").get_attribute("data-mobile-view") == "config"
        console_problems.clear()  # 上面的失败响应会被浏览器按预期记录到控制台。

        await page.evaluate(
            """
            () => {
              handleMsg({type: 'init', items: [
                {hash: 'OLD', name: 'Old', status: 'pending', category: '电影'}
              ]});
              handleMsg({type: 'init', items: [
                {hash: 'NEW', name: 'New', status: 'pending', category: '电影'}
              ]});
            }
            """
        )
        assert await page.locator("#tbody tr").count() == 1
        assert "New" in await page.locator("#tbody").inner_text()
        assert "Old" not in await page.locator("#tbody").inner_text()

        # 上一步的 401 已把页面按严格模式置为只读；重新问一次服务端，
        # 回到这台 NAS 的真实模式再继续测下载（trusted 下应立即恢复可写）。
        await page.evaluate("() => loadAuthState()")
        await page.wait_for_timeout(150)
        await page.evaluate(
            """
            () => {
              handleMsg({type: 'init', items: [
                {hash: 'MOVIE', name: 'Movie', status: 'pending', category: '电影'},
                {hash: 'MUSIC', name: 'Music', status: 'pending', category: '音乐'}
              ]});
              setFilter('电影');
              selectAllVisible();
              return downloadSelected();
            }
            """
        )
        download = next(request for request in requests if request["url"].endswith("/api/download"))
        assert download["body"] == {"hashes": ["MOVIE"]}
        assert console_problems == []
        await browser.close()


@pytest.mark.asyncio
async def test_frontend_paginates_large_library_and_resets_on_filter(static_server_url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) {
                super();
                this.url = url;
                this.readyState = 0;
                setTimeout(() => {
                  if (this.readyState !== 0) return;
                  this.readyState = 1;
                  const ev = new Event("open");
                  this.onopen?.(ev);
                  this.dispatchEvent(ev);
                }, 0);
              }
              send() {}
              close(code = 1000, reason = "") {
                this.readyState = 3;
                const ev = typeof CloseEvent === "function"
                  ? new CloseEvent("close", { code, reason })
                  : Object.assign(new Event("close"), { code, reason });
                this.onclose?.(ev);
                this.dispatchEvent(ev);
              }
            };
            """
        )
        await page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        await page.goto(static_server_url, wait_until="domcontentloaded")
        await page.evaluate(
            """
            () => {
              const items = Array.from({length: 250}, (_, index) => ({
                hash: 'H' + String(index).padStart(3, '0'),
                name: 'Item ' + String(index).padStart(3, '0'),
                status: 'pending',
                category: '电影',
              }));
              handleMsg({type: 'init', items});
            }
            """
        )

        assert await page.locator("#tbody tr").count() == 200
        assert await page.locator("#pageInfo").inner_text() == "第 1 / 2 页 · 共 250 条"
        assert "Item 000" in await page.locator("#tbody").inner_text()
        assert "Item 249" not in await page.locator("#tbody").inner_text()

        await page.locator("#nextPageBtn").click()
        assert await page.locator("#tbody tr").count() == 50
        assert "Item 249" in await page.locator("#tbody").inner_text()
        assert "Item 000" not in await page.locator("#tbody").inner_text()

        await page.evaluate("() => setFilter('电影')")
        assert await page.evaluate("() => currentPage") == 1
        assert await page.locator("#tbody tr").count() == 200

        await page.locator("#nextPageBtn").click()
        await page.locator("#searchInput").fill("Item 249")
        assert await page.evaluate("() => currentPage") == 1
        assert await page.locator("#tbody tr").count() == 1
        assert "Item 249" in await page.locator("#tbody").inner_text()
        assert not await page.locator("#pagination").is_visible()

        await page.locator("#searchInput").fill("")
        assert await page.locator("#tbody tr").count() == 200
        await browser.close()


@pytest.mark.asyncio
async def test_frontend_api_timeout_is_reported_as_timeout(static_server_url):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) {
                super();
                this.url = url;
                this.readyState = 0;
                setTimeout(() => {
                  if (this.readyState !== 0) return;
                  this.readyState = 1;
                  const ev = new Event("open");
                  this.onopen?.(ev);
                  this.dispatchEvent(ev);
                }, 0);
              }
              send() {}
              close(code = 1000, reason = "") {
                this.readyState = 3;
                const ev = typeof CloseEvent === "function"
                  ? new CloseEvent("close", { code, reason })
                  : Object.assign(new Event("close"), { code, reason });
                this.onclose?.(ev);
                this.dispatchEvent(ev);
              }
            };
            """
        )
        await page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        await page.goto(static_server_url, wait_until="domcontentloaded")
        result = await page.evaluate(
            """
            async () => {
              window.fetch = (url, options) => new Promise((resolve, reject) => {
                options.signal.addEventListener('abort', () =>
                  reject(new DOMException('Aborted', 'AbortError'))
                );
              });
              const error = await new MagnetApiClient({timeoutMs: 20})
                .fetch('/api/never')
                .catch((cause) => cause);
              return {code: error.code, status: error.status, message: error.message};
            }
            """
        )

        assert result == {
            "code": "request_timeout",
            "status": 0,
            "message": "NAS 响应超时",
        }
        await browser.close()


@pytest.mark.asyncio
async def test_frontend_tracker_panel_loads_and_refreshes_in_real_browser(static_server_url):
    """回归 FE-1 (P0)：真实浏览器下 app.js 必须向 trackerController 注入 apiClient。"""
    calls: list[tuple[str, str]] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) { super(); this.url = url; this.readyState = 1; }
              send() {}
              close() { this.readyState = 3; }
            };
            """
        )

        async def handle_api(route, request):
            path = request.url.split("?")[0]
            calls.append((request.method, path))
            if path.endswith("/api/auth"):
                payload = {
                    "mode": "trusted",
                    "trusted": True,
                    "write": True,
                    "required": False,
                    "key": "not_required",
                    "reason": "trusted_lan",
                }
            elif path.endswith("/api/trackers") or path.endswith("/api/trackers/refresh"):
                payload = {
                    "enabled": True,
                    "count": 42,
                    "last_success": "2026-12-25T02:00:00+00:00",
                    "next_refresh": "2026-12-26T02:00:00+00:00",
                    "last_error": None,
                    "sources": ["https://example.test/trackers.txt"],
                }
            else:
                payload = {"items": [], "total": 0}
            await route.fulfill(
                status=200, content_type="application/json", body=json.dumps(payload)
            )

        await page.route("**/api/**", handle_api)
        await page.goto(static_server_url, wait_until="domcontentloaded")
        await expect(page.locator("#trackerStatus")).to_contain_text("缓存 42 条")

        tracker_status = await page.locator("#trackerStatus").inner_text()
        tracker_disabled = await page.locator("#trackerEnabled").is_disabled()
        tracker_indeterminate = await page.locator("#trackerEnabled").evaluate(
            "(el) => el.indeterminate"
        )
        refresh_disabled = await page.locator("#refreshTrackersBtn").is_disabled()

        async with page.expect_response("**/api/trackers/refresh", timeout=5000):
            await page.locator("#refreshTrackersBtn").click()
        await browser.close()

    assert "缓存 42 条" in tracker_status
    assert "未确认" not in tracker_status
    assert tracker_disabled is False
    assert tracker_indeterminate is False
    assert refresh_disabled is False
    assert any(method == "GET" and path.endswith("/api/trackers") for method, path in calls)
    assert any(
        method == "POST" and path.endswith("/api/trackers/refresh") for method, path in calls
    )


@pytest.mark.asyncio
async def test_frontend_server_paged_filter_and_clear_recovers_full_library(static_server_url):
    """回归 FE-2 (P1)：服务端分页下搜索命中少量结果再清空时，必须重新拉回完整分页列表与全库计数。"""
    all_items = [
        {
            "hash": f"H{i:04d}",
            "name": "Matrix 2160p" if i == 0 else f"Film {i:04d} 2160p",
            "status": "pending",
            "category": "电影",
            "created_at": f"2026-12-25T00:{i // 60:02d}:{i % 60:02d}+00:00",
        }
        for i in range(250)
    ]
    all_counts = {
        "all": 250,
        "waiting": 250,
        "active": 0,
        "paused": 0,
        "done": 0,
        "failed": 0,
        "skipped": 0,
        "unknown": 0,
    }

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) { super(); this.url = url; this.readyState = 1; }
              send() {}
              close() { this.readyState = 3; }
            };
            """
        )

        async def handle_api(route, request):
            from urllib.parse import parse_qs, urlsplit

            parts = urlsplit(request.url)
            if parts.path.endswith("/api/auth"):
                payload = {
                    "mode": "trusted",
                    "trusted": True,
                    "write": True,
                    "required": False,
                    "key": "not_required",
                    "reason": "trusted_lan",
                }
            elif parts.path.endswith("/api/items"):
                qs = parse_qs(parts.query)
                q = (qs.get("q") or [""])[0].lower()
                matched = [it for it in all_items if not q or q in it["name"].lower()]
                page_rows = matched[:200]
                payload = {
                    "items": page_rows,
                    "total": len(matched),
                    "next_cursor": "cur-p2" if len(matched) > 200 else None,
                    "counts": all_counts,
                }
            else:
                payload = {}
            await route.fulfill(
                status=200, content_type="application/json", body=json.dumps(payload)
            )

        await page.route("**/api/**", handle_api)
        await page.goto(static_server_url, wait_until="domcontentloaded")
        await expect(page.locator("#tbody tr")).to_have_count(200)
        assert await page.locator("#totalCount").inner_text() == "250"

        await page.locator("#searchInput").fill("Matrix")
        await expect(page.locator("#tbody tr")).to_have_count(1)
        assert await page.locator("#totalCount").inner_text() == "250"

        await page.locator("#searchInput").fill("")
        await expect(page.locator("#tbody tr")).to_have_count(200)
        assert await page.locator("#totalCount").inner_text() == "250"
        await browser.close()


@pytest.mark.asyncio
async def test_frontend_watch_ws_no_livelock_and_seen_at_prune_preserves_server_ts(
    static_server_url,
):
    """回归 FE-3 (P1) & FE-4 (P2)：watchWs 不取消在途退避计时器；_pruneMaps 保留服务端时间戳且不提前中断。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) {
                super();
                this.url = url;
                this.readyState = 1;
                setTimeout(() => {
                  const ev = new Event("open");
                  this.onopen?.(ev);
                  this.dispatchEvent(ev);
                }, 0);
              }
              send() {}
              close() { this.readyState = 3; }
            };
            """
        )

        async def handle_api(route, request):
            if request.url.split("?")[0].endswith("/api/auth"):
                payload = {
                    "mode": "trusted",
                    "trusted": True,
                    "write": True,
                    "required": False,
                    "key": "not_required",
                    "reason": "trusted_lan",
                }
            else:
                payload = {}
            await route.fulfill(
                status=200, content_type="application/json", body=json.dumps(payload)
            )

        await page.route("**/api/**", handle_api)
        await page.goto(static_server_url, wait_until="domcontentloaded")
        await page.wait_for_function("() => statusRequestSeq > 0 && !statusInFlight", timeout=5000)

        result = await page.evaluate(
            """
            () => {
              // 1) watchWs 已有挂起退避计时器时，重复调用不得递增 misses 或重置 timer
              wsHeartbeatMisses = 5;
              wsLastMessageAt = Date.now() - 120000;
              watchWs();
              const timerAfterFirst = wsReconnectBackoffTimer;
              const missesAfterFirst = wsHeartbeatMisses;
              watchWs();
              const timerAfterSecond = wsReconnectBackoffTimer;
              const missesAfterSecond = wsHeartbeatMisses;
              clearTimeout(wsReconnectBackoffTimer);
              wsReconnectBackoffTimer = null;

              // 2) _pruneMaps 保留可见条目原始服务端时间戳（不覆盖为 Date.now()）并继续淘汰不可见项
              const state = new MagnetItemState();
              const serverTs = Date.parse("2025-01-01T00:00:00Z");
              state.upsert({ hash: "VIS", name: "Visible", updated_at: "2025-01-01T00:00:00Z" });
              for (let i = 0; i < 5020; i += 1) {
                state.seenAt.set("OLD_" + i, serverTs + i);
              }
              state._pruneMaps();
              return {
                sameTimer: timerAfterFirst !== null && timerAfterFirst === timerAfterSecond,
                missesStable: missesAfterFirst === 6 && missesAfterSecond === 6,
                visTsPreserved: state.seenAt.get("VIS") === serverTs,
                prunedToLimit: state.seenAt.size === 5000,
              };
            }
            """
        )
        await browser.close()

    assert result == {
        "sameTimer": True,
        "missesStable": True,
        "visTsPreserved": True,
        "prunedToLimit": True,
    }


@pytest.mark.asyncio
async def test_frontend_o1_row_toggle_live_patch_and_batch_event(static_server_url):
    """验证性能优化不变量：勾选行与 WS 单行更新 O(1) 就地修补 DOM（不重建 <tr>），支持 items_batch_changed。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) { super(); this.url = url; this.readyState = 1; }
              send() {}
              close() { this.readyState = 3; }
            };
            """
        )
        await page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        await page.goto(static_server_url, wait_until="domcontentloaded")
        result = await page.evaluate(
            """
            () => {
              handleMsg({
                type: 'init',
                items: [
                  { hash: 'H1', name: 'Movie 1', category: '电影', status: 'queued', updated_at: '2026-12-26T00:00:00Z' },
                  { hash: 'H2', name: 'Movie 2', category: '电影', status: 'pending', updated_at: '2026-12-26T00:00:01Z' },
                ],
              });
              const rowBefore = document.getElementById('row-H1');
              toggleRow('H1', true);
              const sameNodeAfterToggle = document.getElementById('row-H1') === rowBefore;
              const selectedClass = rowBefore.classList.contains('selected');

              handleMsg({
                type: 'download_result',
                hash: 'H1',
                status: 'downloading',
                progress: 64,
                updated_at: '2026-12-26T00:00:05Z',
              });
              const sameNodeAfterPatch = document.getElementById('row-H1') === rowBefore;
              const patchedText = rowBefore.querySelector('.result-text').textContent;

              handleMsg({
                type: 'items_batch_changed',
                items: [
                  { hash: 'H3', name: 'Batch Item 3', category: '动漫', status: 'pending', updated_at: '2026-12-26T00:00:06Z' },
                ],
              });
              renderTable();
              return {
                sameNodeAfterToggle,
                selectedClass,
                sameNodeAfterPatch,
                patchedText,
                batchAdded: Boolean(document.getElementById('row-H3')),
                totalCount: document.getElementById('totalCount').textContent,
              };
            }
            """
        )
        await browser.close()

    assert result == {
        "sameNodeAfterToggle": True,
        "selectedClass": True,
        "sameNodeAfterPatch": True,
        "patchedText": "下载中 64%",
        "batchAdded": True,
        "totalCount": "3",
    }


@pytest.mark.asyncio
async def test_frontend_round2_setpage_layout_and_sync_fixes(static_server_url):
    """回归验证第二轮前端审计修复：setPage 保新、.inspector/.stat 布局、el() 空节点与 aria-*、JOB_STATUS.failed。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        await page.add_init_script(
            """
            window.WebSocket = class extends EventTarget {
              static CONNECTING = 0; static OPEN = 1; static CLOSING = 2; static CLOSED = 3;
              constructor(url) { super(); this.url = url; this.readyState = 1; }
              send() {}
              close() { this.readyState = 3; }
            };
            """
        )
        await page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )
        await page.goto(static_server_url, wait_until="domcontentloaded")
        result = await page.evaluate(
            """
            () => {
              // 1) setPage 保留在途 WS 写入的较新版本条目（不被较旧 REST 快照吞掉）
              const st = new MagnetItemState();
              st.upsert({
                hash: "H1",
                name: "Newer",
                status: "downloading",
                updated_at: "2026-12-26T00:00:10Z",
              });
              st.setPage([
                { hash: "H1", name: "Older", status: "queued", updated_at: "2026-12-26T00:00:05Z" },
                { hash: "H2", name: "Fresh", status: "pending", updated_at: "2026-12-26T00:00:05Z" },
              ]);
              const keptNewer = st.items.get("H1")?.status === "downloading" && st.items.has("H2");

              // 2) .inspector 与 .stat 布局均为垂直 flex 列，且 .sidebar-scroll 不与 .activity 平分高度
              const inspectorStyle = getComputedStyle(document.querySelector(".inspector"));
              const inspectorScrollStyle = getComputedStyle(
                document.querySelector(".inspector-scroll")
              );
              const sidebarScrollStyle = getComputedStyle(
                document.querySelector(".sidebar-scroll")
              );
              const statStyle = getComputedStyle(document.querySelector(".stat"));
              const valRect = document.querySelector(".stat .stat-value").getBoundingClientRect();
              const lblRect = document.querySelector(".stat .stat-label").getBoundingClientRect();

              // 3) el() 过滤空字符串子节点并保留布尔 aria-* 属性
              const built = el("button", { "aria-pressed": false }, "", "ok");

              // 4) JOB_STATUS 支持 failed 状态
              const failedOk = jobLabel("failed") === "失败" && jobTone("failed") === "failed";

              return {
                keptNewer,
                inspectorFlexCol:
                  inspectorStyle.display === "flex" && inspectorStyle.flexDirection === "column",
                inspectorScrollGrows: inspectorScrollStyle.flexGrow === "1",
                sidebarScrollNoSplit: sidebarScrollStyle.flexGrow === "0",
                statFlexCol: statStyle.display === "flex" && statStyle.flexDirection === "column",
                statStacked: lblRect.top > valRect.top,
                elAriaFalse: built.getAttribute("aria-pressed") === "false",
                elNoEmptyText: built.childNodes.length === 1 && built.textContent === "ok",
                failedOk,
              };
            }
            """
        )
        await browser.close()

    assert result == {
        "keptNewer": True,
        "inspectorFlexCol": True,
        "inspectorScrollGrows": True,
        "sidebarScrollNoSplit": True,
        "statFlexCol": True,
        "statStacked": True,
        "elAriaFalse": True,
        "elNoEmptyText": True,
        "failedOk": True,
    }
