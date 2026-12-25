"""Tests for API key authentication middleware."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from magnet_harvester.bus import EventType
from tests.fixtures import asgi_client
from magnet_harvester.config import settings
from magnet_harvester.main import app

import magnet_harvester.assembly as assembly_module


class _FakeCrawler:
    """Minimal crawler double — avoids real Scrapling/SQLite init."""

    def __init__(self, config, site_auth=None):
        self.max_depth = 3

    async def start(self):
        pass

    async def stop(self):
        pass


class _FakeQbit:
    def __init__(self, config):
        pass

    async def ping(self):
        return True

    async def close(self):
        pass

    def get_stats(self):
        return {}


class _FakeSyncLoop:
    def __init__(
        self, qbit_client, store, bus, task_manager=None, downloads=None, poll_interval=2.0
    ):
        pass

    async def start(self):
        pass

    async def stop(self):
        pass


class _FakeBroadcaster:
    def __init__(self, bus, store=None):
        pass


@pytest.fixture
def client(monkeypatch):
    # 这一组锁的是「非信任模式（未来外网）」的旧语义：写必须带 key。
    # 默认的 N23 信任模式见 tests/test_auth_trust_model.py。
    monkeypatch.setattr(settings, "AUTH_MODE", "strict")
    monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", True)
    monkeypatch.setattr(assembly_module, "MagnetCrawler", _FakeCrawler)
    monkeypatch.setattr(assembly_module, "Aria2BridgeClient", _FakeQbit)
    monkeypatch.setattr(assembly_module, "QBitSyncLoop", _FakeSyncLoop)
    monkeypatch.setattr(assembly_module, "WSBroadcaster", _FakeBroadcaster)
    with asgi_client(app) as c:
        ctx = c.app.state.ctx
        ctx.core.pipeline.admit_crawl_target = AsyncMock(return_value="https://example.com")
        ctx.runtime.api_key = "test-secret-key-123"
        yield c


class TestAPIKeyAuth:
    """Verify sensitive endpoints require API key."""

    def test_crawl_without_key_returns_401(self, client):
        r = client.post("/api/crawl", json={"url": "https://example.com", "depth": 1})
        assert r.status_code == 401

    def test_crawl_with_valid_key_succeeds(self, client):
        r = client.post(
            "/api/crawl",
            json={"url": "https://example.com", "depth": 1},
            headers={"X-API-Key": "test-secret-key-123"},
        )
        assert r.status_code == 200

    def test_crawl_with_invalid_key_returns_401(self, client):
        r = client.post(
            "/api/crawl",
            json={"url": "https://example.com", "depth": 1},
            headers={"X-API-Key": "wrong-key"},
        )
        assert r.status_code == 401

    def test_download_without_key_returns_401(self, client):
        r = client.post("/api/download", json={"hashes": ["abc123"]})
        assert r.status_code == 401

    def test_download_with_key_succeeds(self, client):
        r = client.post(
            "/api/download",
            json={"hashes": ["abc123"]},
            headers={"X-API-Key": "test-secret-key-123"},
        )
        assert r.status_code == 200

    def test_reclassify_without_key_returns_401(self, client):
        r = client.post("/api/reclassify", json={"hashes": ["abc123"]})
        assert r.status_code == 401

    def test_config_put_without_key_returns_401(self, client):
        r = client.put("/api/config", json={"aria2_rpc_url": "http://new.host:8080"})
        assert r.status_code == 401

    def test_config_get_without_key_returns_401(self, client):
        """strict 下读配置也要 key：qB 主机/用户名也是内部拓扑信息。"""
        r = client.get("/api/config")
        assert r.status_code == 401
        assert r.json()["code"] == "api_key_missing"

    def test_config_get_with_valid_key_succeeds(self, client):
        r = client.get("/api/config", headers={"X-API-Key": "test-secret-key-123"})
        assert r.status_code == 200
        body = r.json()
        assert {"aria2_rpc_url", "aria2_save_path", "aria2_secret_configured"} <= set(body)
        assert "aria2_secret" not in body

    def test_delete_items_without_key_returns_401(self, client):
        r = client.delete("/api/items")
        assert r.status_code == 401

    def test_delete_items_broadcasts_items_cleared(self, client):
        events = []

        async def capture(event):
            events.append(event)

        client.app.state.ctx.core.bus.subscribe(EventType.ITEMS_CLEARED, capture)
        r = client.delete(
            "/api/items",
            params={"scope": "all"},
            headers={"X-API-Key": "test-secret-key-123"},
        )

        assert r.status_code == 200
        assert [event.type for event in events] == [EventType.ITEMS_CLEARED]

    def test_read_endpoints_still_open(self, client):
        """GET endpoints should remain unauthenticated for UI access."""
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/items").status_code == 200
        assert client.get("/api/health").status_code == 200
        # 连接配置含内部地址/用户名，strict 下读也要 key（trusted 局域网仍开放）
        assert client.get("/api/config").status_code == 401
        # 只读开放不等于写开放：PUT/DELETE 仍要 key
        assert client.put("/api/config", json={"aria2_rpc_url": "http://x:8080"}).status_code == 401
        assert client.delete("/api/items").status_code == 401

    def test_no_key_config_allows_all(self, client):
        """When API_KEY is empty, auth is disabled (backward compat)."""
        client.app.state.ctx.runtime.api_key = ""
        r = client.post("/api/crawl", json={"url": "https://example.com", "depth": 1})
        assert r.status_code == 200

    def test_crawl_with_non_ascii_key_returns_401_not_500(self, client):
        """非 ASCII API Key 按认证失败处理（对齐 WS 路径），不得返回 500。

        HTTP 头经 latin-1 字节传输：Starlette 解码后得到含非 ASCII 字符的 str，
        secrets.compare_digest 对其抛 TypeError。用 bytes header 模拟真实网络字节流。
        """
        client.app.state.ctx.runtime.api_key = "café-key"
        r = client.post(
            "/api/crawl",
            json={"url": "https://example.com", "depth": 1},
            headers={"X-API-Key": "café-key".encode("latin-1")},
        )
        assert r.status_code == 401  # 当前实现: 500（TypeError 未捕获）

    def test_auth_fail_limiter_works_across_event_loops_and_resets(self, monkeypatch):
        """跨多个独立 event loop 触发认证失败不应出现 asyncio.Lock 绑定冲突，且限流与重置生效。"""
        from limits import RateLimitItemPerMinute

        from magnet_harvester.utils import auth as auth_mod

        monkeypatch.setattr(settings, "AUTH_MODE", "strict")
        monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", False)
        monkeypatch.setattr(auth_mod, "_AUTH_FAIL_LIMIT", RateLimitItemPerMinute(2))
        monkeypatch.setattr(assembly_module, "MagnetCrawler", _FakeCrawler)
        monkeypatch.setattr(assembly_module, "Aria2BridgeClient", _FakeQbit)
        monkeypatch.setattr(assembly_module, "QBitSyncLoop", _FakeSyncLoop)
        monkeypatch.setattr(assembly_module, "WSBroadcaster", _FakeBroadcaster)

        statuses = []
        for _ in range(3):
            with asgi_client(app) as c:
                c.app.state.ctx.runtime.api_key = "test-secret-key-123"
                statuses.append(c.get("/api/config").status_code)
        assert statuses == [401, 401, 429]

        auth_mod.reset_auth_rate_limiter()
        with asgi_client(app) as c:
            c.app.state.ctx.runtime.api_key = "test-secret-key-123"
            assert c.get("/api/config").status_code == 401
