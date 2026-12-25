"""Real-browser smoke tests for the static Web UI module seams."""

from __future__ import annotations

import functools
import http.server
import json
import threading
from pathlib import Path

import pytest
from playwright.async_api import async_playwright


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
