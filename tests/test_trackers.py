from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from magnet_harvester.api.routes import router
from magnet_harvester.config import settings
from magnet_harvester.context.app_context import AppContext, AppServices, CoreServices, RuntimeState
from magnet_harvester.services.trackers import SOURCES, MAX_TRACKERS, TrackerService, parse_trackers
from magnet_harvester.utils.bg_tasks import BGTaskManager
from tests.test_aria2_client import GID, MAGNET, make_client, reply

T1 = "udp://tracker.example:80/announce"
T2 = "https://tracker.example/announce?a=1&b=2"


def test_parse_and_append_preserves_original():
    assert parse_trackers(f"\n{T1}\n{T1}\nfile:///tmp/a\nhttps://\nhttps://u:p@a/a\n{T2}") == [
        T1,
        T2,
    ]
    service = TrackerService(None)
    service.trackers = [T1, T2, T2]
    uri = MAGNET + "&dn=A%20B&tr=udp%3A%2F%2Ftracker.example%3A80%2Fannounce"
    augmented = service.augment(uri)
    assert augmented.startswith(uri + "&tr=")
    assert parse_qs(urlsplit(augmented).query)["tr"] == [T1, T2]
    assert service.augment(augmented) == augmented
    assert "&tr=" in service.augment(MAGNET.replace("magnet:", "MAGNET:"))
    service.enabled = False
    assert service.augment(uri) == uri
    assert service.augment("https://example.test") == "https://example.test"


async def test_refresh_persists_reload_and_failure_falls_back(tmp_path):
    service = TrackerService(tmp_path / "trackers.json")
    service._fetch = AsyncMock(return_value=[T1, T2])
    status = await service.refresh()
    assert status["count"] == 2
    assert status["last_error"] is None
    success = status["last_success"]
    await service.set_enabled(False)
    restored = TrackerService(service.cache_path)
    await restored.load()
    assert restored.trackers == [T1, T2]
    assert restored.status()["last_success"] == success
    assert restored.status()["next_refresh"] is None
    assert restored.enabled is False
    await restored.set_enabled(True)
    restored._fetch = AsyncMock(side_effect=httpx.ConnectError("offline"))
    status = await restored.refresh()
    assert status["count"] == 2 and status["last_success"] == success
    assert status["last_error"]
    assert restored.augment(MAGNET) != MAGNET


@pytest.mark.parametrize(
    "text", ["broken", "[]", '{"enabled":1}', '{"enabled":true,"trackers":[3],"last_success":null}']
)
async def test_corrupt_cache_is_nonfatal(tmp_path, text):
    path = tmp_path / "trackers.json"
    path.write_text(text)
    service = TrackerService(path)
    await service.load()
    assert service.last_error
    assert service.augment(MAGNET) == MAGNET


async def test_missing_cache_and_persist_failure(tmp_path, monkeypatch):
    service = TrackerService(tmp_path / "trackers.json")
    await service.load()
    assert service.last_error is None
    service._fetch = AsyncMock(return_value=[T1])

    def fail(*args):
        raise OSError("read-only")

    monkeypatch.setattr(service, "_persist", fail)
    with pytest.raises(OSError):
        await service.set_enabled(False)
    assert service.enabled
    await service.refresh()
    assert not service.trackers and service.last_error


@pytest.mark.parametrize(
    "status,text,success",
    [
        (200, T1, True),
        (200, "<html>oops</html>", False),
        (302, "", False),
        (500, "", False),
        (200, "x" * 262145, False),
    ],
    ids=["ok", "html-body", "redirect-302", "http-500", "oversized-body"],
)
async def test_fixed_source_fetch_validation(tmp_path, monkeypatch, status, text, success):
    original = httpx.AsyncClient

    def handler(request):
        assert str(request.url) in SOURCES
        return httpx.Response(status, text=text, headers={"Location": "http://127.0.0.1"})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    service = TrackerService(tmp_path / "trackers.json")
    result = await service.refresh()
    assert (result["count"] == 1) is success
    assert (result["last_error"] is None) is success


async def test_background_daily_schedule_disable_reenable_and_shutdown(tmp_path):
    service = TrackerService(tmp_path / "trackers.json", enabled=False)
    service._fetch = AsyncMock(return_value=[T1])
    manager = BGTaskManager()
    service.start(manager)
    service.start(manager)
    await asyncio.sleep(0)
    assert manager.active_count == 1 and service._fetch.await_count == 0
    await service.set_enabled(True)
    for _ in range(100):
        if service.last_success:
            break
        await asyncio.sleep(0.01)
    assert service._fetch.await_count == 2
    assert timedelta(hours=23) < service._due - datetime.now(timezone.utc) <= timedelta(hours=24)
    await service.set_enabled(False)
    await service.set_enabled(True)
    await asyncio.sleep(0.02)
    assert service._fetch.await_count == 2
    await manager.shutdown()
    assert service._task.done()


async def test_fresh_cache_does_not_fetch_on_start(tmp_path):
    service = TrackerService(tmp_path / "trackers.json")
    service._fetch = AsyncMock(return_value=[T1])
    await service.refresh()
    restored = TrackerService(service.cache_path)
    await restored.load()
    restored._fetch = AsyncMock(return_value=[T2])
    manager = BGTaskManager()
    restored.start(manager)
    await asyncio.sleep(0.01)
    restored._fetch.assert_not_awaited()
    await manager.shutdown()


async def test_only_new_add_uri_is_augmented(tmp_path):
    calls = []

    def handler(request):
        import json

        body = json.loads(request.content)
        calls.append(body)
        if body["method"] == "aria2.addUri":
            return reply(request, GID)
        return reply(request, {"gid": GID, "status": "active"})

    service = TrackerService(tmp_path / "trackers.json")
    service.trackers = [T1]
    client = make_client(tmp_path, handler)
    client.trackers = service
    assert await client.add_magnet(MAGNET, "电影")
    service.trackers = [T2]
    assert await client.add_magnet(MAGNET, "电影")
    adds = [c for c in calls if c["method"] == "aria2.addUri"]
    assert len(adds) == 1
    assert parse_qs(urlsplit(adds[0]["params"][1][0]).query)["tr"] == [T1]
    assert all(c["method"] in {"aria2.addUri", "aria2.tellStatus"} for c in calls)
    await client.close()


async def test_api_contract_and_write_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_MODE", "strict")
    service = TrackerService(tmp_path / "trackers.json")
    service._fetch = AsyncMock(return_value=[T1])
    app = FastAPI()
    app.include_router(router)
    app.state.ctx = AppContext(
        core=CoreServices(None, None, None, None, None, None),
        app_services=AppServices(trackers=service),
        runtime=RuntimeState(api_key="secret"),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/trackers")
        assert set(response.json()) == {
            "enabled",
            "count",
            "last_success",
            "last_error",
            "source",
            "sources",
            "next_refresh",
        }
        assert (await client.put("/api/trackers", json={"enabled": False})).status_code == 401
        assert (await client.post("/api/trackers/refresh")).status_code == 401
        headers = {"X-API-Key": "secret"}
        response = await client.post("/api/trackers/refresh", headers=headers)
        assert response.status_code == 200 and response.json()["count"] == 1
        response = await client.put("/api/trackers", json={"enabled": False}, headers=headers)
        assert response.status_code == 200 and response.json()["enabled"] is False
        for body in ({"enabled": "false"}, {"enabled": True, "url": "http://localhost"}):
            assert (
                await client.put("/api/trackers", json=body, headers=headers)
            ).status_code == 422


async def test_hot_replacement_factory_retains_shared_service(tmp_path, monkeypatch):
    from magnet_harvester.assembly import build_runtime
    from magnet_harvester.aria2_client import Aria2BridgeClient

    monkeypatch.setattr(settings, "STORE_DB_PATH", str(tmp_path / "items.db"))
    runtime = build_runtime()
    service = runtime.ctx.app_services.trackers
    factory = runtime.ctx.runtime.qbit_runtime.client_factory
    replacement = factory(config=settings.aria2)
    assert isinstance(replacement, Aria2BridgeClient)
    assert replacement.trackers is runtime.ctx.core.qbit.trackers is service
    service.trackers = [T1]
    assert replacement.trackers.augment(MAGNET) != MAGNET
    await service.set_enabled(False)
    assert replacement.trackers.augment(MAGNET) == MAGNET
    await replacement.close()
    await runtime.stop()


async def test_stale_cache_refresh_does_not_block_magnets(tmp_path):
    service = TrackerService(tmp_path / "trackers.json")
    service._persist(True, [T1], datetime.now(timezone.utc) - timedelta(days=2))
    await service.load()
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_fetch(source):
        started.set()
        await release.wait()
        return [T2]

    service._fetch = blocked_fetch
    manager = BGTaskManager()
    service.start(manager)
    await asyncio.wait_for(started.wait(), timeout=1)
    assert parse_qs(urlsplit(service.augment(MAGNET)).query)["tr"] == [T1]
    await manager.shutdown()
    assert service.trackers == [T1]
    restored = TrackerService(service.cache_path)
    await restored.load()
    assert restored.trackers == [T1]


async def test_actual_hot_swap_shares_trackers(tmp_path, monkeypatch):
    from magnet_harvester.assembly import build_runtime
    from magnet_harvester.aria2_client import Aria2BridgeClient
    from magnet_harvester.config import Settings

    monkeypatch.setattr(settings, "STORE_DB_PATH", str(tmp_path / "items.db"))
    monkeypatch.setattr(Aria2BridgeClient, "ping", AsyncMock(return_value=True))
    monkeypatch.setattr(Settings, "persist_aria2_config", lambda *args: None)
    # 不改变测试进程共享的 settings 值。
    monkeypatch.setattr(Settings, "commit_aria2_config", lambda *args: None)
    runtime = build_runtime()
    service = runtime.ctx.app_services.trackers
    service.trackers = [T1]
    old = runtime.ctx.core.qbit
    result = await runtime.ctx.runtime.qbit_runtime.replace_aria2_config(
        "http://new-nas:6800/jsonrpc", "new-secret", "/vol3/1000/Downloads"
    )
    assert result["connected"]
    assert runtime.ctx.core.qbit is not old
    assert runtime.ctx.core.qbit.trackers is service
    assert parse_qs(urlsplit(runtime.ctx.core.qbit.trackers.augment(MAGNET)).query)["tr"] == [T1]
    await runtime.stop()


async def test_two_sources_merge_dedupe_bound_and_filter_wss(tmp_path, monkeypatch):
    original = httpx.AsyncClient
    seen = []

    def handler(request):
        seen.append(str(request.url))
        text = T1 if str(request.url) == SOURCES[0] else f"{T1}\n{T2}\nwss://example.test/announce"
        return httpx.Response(200, text=text)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw)
    )
    service = TrackerService(tmp_path / "trackers.json")
    status = await service.refresh()
    assert set(seen) == set(SOURCES)
    assert service.trackers == [T1, T2]
    assert status["sources"] == list(SOURCES) and status["source"] == SOURCES[0]
    assert status["last_error"] is None
    service._fetch = AsyncMock(
        side_effect=[
            [f"udp://first{i}.test/announce" for i in range(MAX_TRACKERS - 1)],
            [T1, T2],
        ]
    )
    await service.refresh()
    assert len(service.trackers) == MAX_TRACKERS and service.trackers[-1] == T1


@pytest.mark.parametrize("failed_index", [0, 1])
@pytest.mark.parametrize("slow", [False, True])
async def test_partial_failure_retains_successful_source(tmp_path, monkeypatch, failed_index, slow):
    from magnet_harvester.services import trackers as module

    monkeypatch.setattr(module, "FETCH_TIMEOUT", 0.02)
    service = TrackerService(tmp_path / "trackers.json")
    service._persist(True, [T2], datetime.now(timezone.utc) - timedelta(days=2))
    await service.load()

    async def fetch(source):
        if source == SOURCES[failed_index]:
            if slow:
                await asyncio.sleep(10)
            raise httpx.ConnectError("offline")
        return [T1]

    service._fetch = fetch
    status = await service.refresh()
    assert service.trackers == [T1]
    assert "部分源" in status["last_error"] and SOURCES[failed_index] in status["last_error"]
    assert ("TimeoutError" if slow else "ConnectError") in status["last_error"]
    restored = TrackerService(service.cache_path)
    await restored.load()
    assert restored.trackers == [T1] and restored.last_success == service.last_success


async def test_all_sources_fail_preserves_disk_and_success(tmp_path):
    service = TrackerService(tmp_path / "trackers.json")
    service._fetch = AsyncMock(return_value=[T1])
    await service.refresh()
    before = service.cache_path.read_bytes()
    success = service.last_success
    service._fetch = AsyncMock(side_effect=httpx.ConnectError("offline"))
    status = await service.refresh()
    assert "全部源" in status["last_error"]
    assert all(source in status["last_error"] for source in SOURCES)
    assert service.cache_path.read_bytes() == before
    assert service.trackers == [T1] and service.last_success == success


@pytest.mark.parametrize("refresh", [False, True])
async def test_cancel_during_persist_commits_memory_disk_and_wake(tmp_path, monkeypatch, refresh):
    service = TrackerService(tmp_path / "trackers.json")
    service.trackers = [T2]
    service._fetch = AsyncMock(return_value=[T1])
    service.last_error = "old error"
    old_due = service._due
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    persist = service._persist

    def blocked_persist(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        persist(*args)

    monkeypatch.setattr(service, "_persist", blocked_persist)
    task = BGTaskManager.spawn(service.refresh() if refresh else service.set_enabled(False))
    try:
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()  # shutdown / request timeout 可重复发取消，不能取消提交子任务。
        await asyncio.sleep(0)
        assert not task.done() and service._lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert service._wake.is_set()
    restored = TrackerService(service.cache_path)
    await restored.load()
    assert restored.enabled == service.enabled == refresh
    assert restored.trackers == service.trackers == ([T1] if refresh else [T2])
    assert restored.last_success == service.last_success
    if refresh:
        assert service.last_success and service.last_error is None and service._due > old_due
    else:
        assert service._due == old_due


@pytest.mark.parametrize(
    "timestamp",
    [
        "9999-12-31T23:59:59+00:00",
        "2026-12-04T00:00:00",
        "invalid",
        12,
    ],
)
async def test_invalid_timestamp_never_partially_applies_cache(tmp_path, timestamp):
    path = tmp_path / "trackers.json"
    path.write_text(json.dumps({"enabled": False, "trackers": [T1], "last_success": timestamp}))
    service = TrackerService(path)
    due = service._due
    await service.load()
    assert service.enabled and service.trackers == [] and service.last_success is None
    assert service._due == due and service.last_error


async def test_network_cancellation_does_not_commit(tmp_path):
    service = TrackerService(tmp_path / "trackers.json")
    started = asyncio.Event()
    finished = []

    async def fetch(source):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.append(source)

    service._fetch = fetch
    task = BGTaskManager.spawn(service.refresh())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(finished) == set(SOURCES)
    assert not service.cache_path.exists() and not service.trackers


async def test_cancelled_commit_task_does_not_spin(tmp_path, monkeypatch):
    service = TrackerService(tmp_path / "trackers.json")
    spawn = BGTaskManager.spawn

    def cancelled_spawn(coro, **kwargs):
        task = spawn(coro, **kwargs)
        task.cancel()
        return task

    monkeypatch.setattr(BGTaskManager, "spawn", cancelled_spawn)
    with pytest.raises(asyncio.CancelledError):
        await service.set_enabled(False)
    assert not service._lock.locked()
