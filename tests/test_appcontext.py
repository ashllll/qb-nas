"""
测试 AppContext — 验证依赖可容器化注入
"""

import sys
import os
import asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi import FastAPI, Depends

from tests.fixtures import asgi_client

from magnet_harvester.store import AsyncItemStore, FakeStore
from magnet_harvester.bus import NullBus
from magnet_harvester.models import MagnetItem
from magnet_harvester.context.app_context import AppContext, CoreServices, QBitRuntime, get_context


def _make_test_context() -> AppContext:
    """创建最小测试用 AppContext"""
    from magnet_harvester.crawler import MagnetCrawler
    from magnet_harvester.classifier import LocalClassifier
    from magnet_harvester.aria2_client import Aria2BridgeClient
    from magnet_harvester.config import Aria2Config, CrawlerConfig
    from magnet_harvester.pipeline import HarvestPipeline

    store = AsyncItemStore(FakeStore())
    bus = NullBus()
    cfg = CrawlerConfig(headless=True, timeout=5)
    crawler = MagnetCrawler(config=cfg)
    classifier = LocalClassifier()
    qbit = Aria2BridgeClient(config=Aria2Config(state_db_path=":memory:"))
    pipeline = HarvestPipeline(
        crawler=crawler, classifier=classifier, qbit=qbit, store=store, bus=bus
    )
    return AppContext(
        core=CoreServices(
            store=store,
            bus=bus,
            pipeline=pipeline,
            crawler=crawler,
            classifier=classifier,
            qbit=qbit,
        ),
    )


def test_appcontext_holds_deps():
    ctx = _make_test_context()
    assert ctx.core.store is not None
    assert ctx.core.bus is not None
    assert ctx.core.pipeline is not None


def test_appcontext_in_endpoint():
    ctx = _make_test_context()
    app = FastAPI()

    @app.get("/test/count")
    async def test_count(ctx: AppContext = Depends(get_context)):
        return {"count": await ctx.core.store.count()}

    app.state.ctx = ctx

    with asgi_client(app) as client:
        resp = client.get("/test/count")
        assert resp.status_code == 200
        assert resp.json()["count"] == 0

        asyncio.run(
            ctx.core.store.add(
                MagnetItem(hash="TEST", name="test", magnet="magnet:?xt=urn:btih:TEST")
            )
        )
        resp = client.get("/test/count")
        assert resp.json()["count"] == 1


def test_appcontext_in_lifespan():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def test_lifespan(app: FastAPI):
        app.state.ctx = _make_test_context()
        yield

    app = FastAPI(lifespan=test_lifespan)

    @app.get("/ping")
    async def ping(ctx: AppContext = Depends(get_context)):
        return {"ok": await ctx.core.store.count() == 0}

    with asgi_client(app) as client:
        resp = client.get("/ping")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True


def test_runtime_context_replaces_qbit_everywhere():
    import asyncio

    from magnet_harvester.config import Aria2Config

    class FakeQbit:
        def __init__(self, config=None):
            self.config = config
            self.ping_ok = True
            self.closed = False

        async def ping(self):
            return self.ping_ok

        async def close(self):
            self.closed = True

    class FakePipeline:
        def __init__(self):
            self.replaced_with = None

        def replace_download_phase(self, new_qbit):
            self.replaced_with = new_qbit

    class FakeSettings:
        def build_aria2_config(self, rpc_url, secret, save_path):
            candidate = Aria2Config(rpc_url=rpc_url, secret=secret, save_path=save_path or "")
            candidate.validate()
            return candidate

        def persist_aria2_config(self, config):
            pass

        def commit_aria2_config(self, config):
            pass

    ctx = _make_test_context()
    old_qbit = FakeQbit()
    ctx.core.qbit = old_qbit
    ctx.core.pipeline = FakePipeline()
    runtime = QBitRuntime.from_context(ctx, settings=FakeSettings(), client_factory=FakeQbit)

    asyncio.run(runtime.replace_aria2_config(rpc_url="http://new:6800", secret="s", save_path=""))

    assert ctx.core.qbit is not old_qbit
    assert ctx.core.qbit.config.rpc_url == "http://new:6800/jsonrpc"
    assert ctx.core.pipeline.replaced_with is ctx.core.qbit
    assert old_qbit.closed is True


@pytest.mark.asyncio
async def test_main_lifespan_populates_runtime_services(monkeypatch):
    import magnet_harvester.main as main_module
    import magnet_harvester.assembly as assembly_module

    class FakeCrawler:
        def __init__(self, config, site_auth=None):
            self.started = False
            self.stopped = False
            self.max_depth = 3
            self.site_auth = site_auth

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

    class FakeQbit:
        def __init__(self, config):
            self.closed = False

        async def ping(self):
            return True

        async def close(self):
            self.closed = True

    class FakeClassifier:
        pass

    class FakeSyncLoop:
        def __init__(
            self,
            qbit_client,
            store,
            bus,
            task_manager=None,
            downloads=None,
            poll_interval=2.0,
        ):
            self.started = False
            self.stopped = False
            self.task_manager = task_manager
            self.downloads = downloads
            self.poll_interval = poll_interval

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

    class FakeBroadcaster:
        def __init__(self, bus, store=None):
            self.bus = bus
            self.store = store
            self.active_count = 0

    monkeypatch.setattr(assembly_module, "MagnetCrawler", FakeCrawler)
    monkeypatch.setattr(assembly_module, "Aria2BridgeClient", FakeQbit)
    monkeypatch.setattr(assembly_module, "LocalClassifier", FakeClassifier)
    monkeypatch.setattr(assembly_module, "QBitSyncLoop", FakeSyncLoop)
    monkeypatch.setattr(assembly_module, "WSBroadcaster", FakeBroadcaster)

    test_app = FastAPI(lifespan=main_module.lifespan)

    async with main_module.lifespan(test_app):
        ctx = test_app.state.ctx
        assert ctx.app_services.action_executor is not None
        assert ctx.app_services.broadcaster is not None
        assert ctx.runtime.bg_manager is not None
        assert ctx.runtime.stats is not None
        assert ctx.runtime.qbit_runtime.transaction_lock is not None


@pytest.mark.asyncio
async def test_main_lifespan_supports_end_to_end_pipeline_flow(monkeypatch, tmp_path):
    import magnet_harvester.main as main_module
    import magnet_harvester.assembly as assembly_module

    # 这个用例走真实 lifespan，若沿用默认相对路径 data/magnet_items.db，
    # 第二次跑测试时会读到上一次留下的条目（重复入库 → 不再下载），变成"跑一次绿、再跑就红"。
    from magnet_harvester.config import settings as app_settings

    monkeypatch.setattr(app_settings, "STORE_BACKEND", "sqlite")
    monkeypatch.setattr(app_settings, "STORE_DB_PATH", str(tmp_path / "items.db"))

    created = {}

    class FakeCrawler:
        def __init__(self, config, site_auth=None):
            self.started = False
            self.stopped = False
            self.max_depth = 3
            self.site_auth = site_auth
            created["crawler"] = self

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

        async def crawl(self, url, depth=1):
            yield {
                "type": "found",
                "item": {
                    "hash": "ABCDEF1234567890",
                    "name": "Example.Movie.2160p",
                    "magnet": "magnet:?xt=urn:btih:ABCDEF1234567890",
                },
            }
            yield {"type": "done", "total": 1, "url": url}

    class FakeClassifier:
        async def classify_stream_batch(self, items, on_result=None):
            if on_result is not None:
                on_result(
                    0,
                    {
                        "category": "电影",
                        "save_path": "电影",
                        "confidence": "high",
                        "reason": "test",
                    },
                )

    class FakeQbit:
        def __init__(self, config):
            self.closed = False
            self.added = []
            created["qbit"] = self

        async def ping(self):
            return True

        async def close(self):
            self.closed = True

        async def add_magnet(self, magnet, category, save_path):
            self.added.append((magnet, category, save_path))
            return True

        def get_stats(self):
            return {}

    class FakeSyncLoop:
        def __init__(
            self,
            qbit_client,
            store,
            bus,
            task_manager=None,
            downloads=None,
            poll_interval=2.0,
        ):
            self.started = False
            self.stopped = False
            self.task_manager = task_manager
            self.downloads = downloads
            self.poll_interval = poll_interval
            created["sync_loop"] = self

        async def start(self):
            self.started = True

        async def stop(self):
            self.stopped = True

    monkeypatch.setattr(assembly_module, "MagnetCrawler", FakeCrawler)
    monkeypatch.setattr(assembly_module, "LocalClassifier", FakeClassifier)
    monkeypatch.setattr(assembly_module, "Aria2BridgeClient", FakeQbit)
    monkeypatch.setattr(assembly_module, "QBitSyncLoop", FakeSyncLoop)

    test_app = FastAPI(lifespan=main_module.lifespan)

    async with main_module.lifespan(test_app):
        ctx = test_app.state.ctx
        await ctx.core.pipeline.execute("https://example.com", depth=1, auto_download=True)

        assert await ctx.core.store.count() == 1
        item = await ctx.core.store.get("ABCDEF1234567890")
        assert item is not None
        assert item.category == "电影"
        assert item.status.value == "queued"
        assert created["qbit"].added == [("magnet:?xt=urn:btih:ABCDEF1234567890", "电影", "电影")]

    assert created["crawler"].started is True
    assert created["crawler"].stopped is True
    assert created["sync_loop"].started is True
    assert created["sync_loop"].stopped is True
    assert created["sync_loop"].poll_interval == assembly_module.settings.ARIA2_SYNC_INTERVAL
    assert created["qbit"].closed is True


def test_main_module_does_not_expose_legacy_runtime_globals():
    import magnet_harvester.main as main_module

    legacy_names = {
        "_store",
        "_bus",
        "_pipeline",
        "_crawler",
        "_classifier",
        "_qbit",
        "_qbit_lock",
        "_broadcaster",
        "_bg",
        "_ensure_qbit_lock",
        "_tool_executor",
        "stats",
    }

    for name in legacy_names:
        assert not hasattr(main_module, name), name


def test_appcontext_runtime_service_slots_are_not_typed_as_any():
    from magnet_harvester.context.app_context import RuntimeState, AppServices

    # 运行时状态字段在 RuntimeState 上
    runtime_hints = RuntimeState.__annotations__
    for field_name in ("stats", "bg_manager"):
        assert "Any" not in str(runtime_hints[field_name]), f"RuntimeState.{field_name}"

    # 用户面向服务字段在 AppServices 上
    app_hints = AppServices.__annotations__
    for field_name in ("broadcaster", "action_executor"):
        assert "Any" not in str(app_hints[field_name]), f"AppServices.{field_name}"


def test_runtime_service_constructor_contracts_are_not_typed_as_any():
    from magnet_harvester.bus import Event, Subscriber
    from magnet_harvester.api.websocket import WSBroadcaster
    from magnet_harvester.errors import ErrorRecord
    from magnet_harvester.pipeline import (
        ClassifyPhase,
        DownloadPhase,
        HarvestPipeline,
    )
    from magnet_harvester.transitions import (
        ClassificationTransitions,
        DiscoveryTransitions,
        DownloadTransitions,
    )
    from magnet_harvester.services.user_actions import UserActionExecutor
    from magnet_harvester.services.qbit_sync import QBitSyncLoop

    event_hints = Event.__annotations__
    error_record_hints = ErrorRecord.__annotations__
    websocket_hints = WSBroadcaster.__init__.__annotations__
    classify_usage_hints = ClassifyPhase.usage.fget.__annotations__
    download_phase_hints = DownloadPhase.__annotations__
    transition_hints = [
        DiscoveryTransitions.__init__.__annotations__,
        ClassificationTransitions.__init__.__annotations__,
        DownloadTransitions.__init__.__annotations__,
    ]
    pipeline_hints = HarvestPipeline.__init__.__annotations__
    action_executor_hints = UserActionExecutor.__init__.__annotations__
    qbit_sync_hints = QBitSyncLoop.__init__.__annotations__

    assert "Any" not in str(event_hints["data"]), "Event.data"
    assert "Any" not in str(Subscriber), "Subscriber"
    assert "Any" not in str(error_record_hints["details"]), "ErrorRecord.details"
    assert "Any" not in str(websocket_hints["store"]), "WSBroadcaster.store"
    assert "Any" not in str(classify_usage_hints["return"]), "ClassifyPhase.usage"
    assert "last_error" in download_phase_hints, "DownloadPhase.last_error"
    assert all("Any" not in str(hints["store"]) for hints in transition_hints)
    assert "Any" not in str(pipeline_hints["store"]), "HarvestPipeline.store"

    for field_name in ("store", "pipeline", "task_manager"):
        assert "Any" not in str(action_executor_hints[field_name]), (
            f"UserActionExecutor.{field_name}"
        )

    for field_name in ("qbit_client", "store"):
        assert "Any" not in str(qbit_sync_hints[field_name]), f"QBitSyncLoop.{field_name}"


def test_core_modules_do_not_keep_stale_any_imports():
    import magnet_harvester.pipeline as pipeline_module
    import magnet_harvester.qbit_client as qbit_client_module

    assert not hasattr(pipeline_module, "Any"), "pipeline.Any"
    assert not hasattr(qbit_client_module, "Any"), "qbit_client.Any"


if __name__ == "__main__":
    test_appcontext_holds_deps()
    test_appcontext_in_endpoint()
    test_appcontext_in_lifespan()
    test_runtime_context_replaces_qbit_everywhere()
    asyncio.run(test_main_lifespan_populates_runtime_services())  # pragma: no cover
    print("=== AppContext tests passed! ===")
