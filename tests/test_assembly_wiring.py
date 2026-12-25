"""Verify build_runtime() wires all components correctly."""

import pytest


@pytest.mark.asyncio
async def test_build_runtime_wires_all_components(monkeypatch):
    import magnet_harvester.assembly as assembly_module
    from magnet_harvester.config import CrawlerConfig, Aria2Config

    class FakeCrawler:
        def __init__(self, config, site_auth=None, tavily=None, task_manager=None):
            assert isinstance(config, CrawlerConfig)
            self._config = config
            self.site_auth = site_auth
            self.max_depth = 3

        async def start(self):
            pass

        async def stop(self):
            pass

    class FakeQbit:
        def __init__(self, config, *, db=None, trackers=None):
            assert isinstance(config, Aria2Config)
            self._config = config
            self.db = db
            self.trackers = trackers
            self.rpc_url = config.rpc_url
            self.save_path = config.save_path
            self.closed = False

        async def ping(self):
            return True

        async def close(self):
            self.closed = True

        def get_stats(self):
            return {}

    monkeypatch.setattr(assembly_module, "MagnetCrawler", FakeCrawler)
    monkeypatch.setattr(assembly_module, "Aria2BridgeClient", FakeQbit)

    runtime = assembly_module.build_runtime()
    ctx = runtime.ctx

    # Every slot must be populated
    assert ctx.core.store is not None, "store missing"
    assert ctx.core.bus is not None, "bus missing"
    assert ctx.core.pipeline is not None, "pipeline missing"
    assert ctx.core.crawler is not None, "crawler missing"
    assert ctx.core.classifier is not None, "classifier missing"
    assert ctx.core.qbit is not None, "qbit missing"
    assert ctx.runtime.stats is not None, "stats missing"
    assert ctx.runtime.bg_manager is not None, "bg_manager missing"
    assert ctx.app_services.broadcaster is not None, "broadcaster missing"
    assert ctx.app_services.action_executor is not None, "action_executor missing"
    assert ctx.runtime.qbit_sync is not None, "qbit_sync missing"
    assert ctx.runtime.qbit_runtime.transaction_lock is not None, "transaction_lock missing"
    from magnet_harvester.errors import ErrorHandler

    assert isinstance(ctx.runtime.error_handler, ErrorHandler), "error_handler missing"
    assert ctx.app_services.observability is not None, "observability missing"
    assert ctx.app_services.item_queries is not None, "item_queries missing"
    assert ctx.runtime.api_key is not None, "api_key missing"

    # SyncLoop must be wired
    assert runtime.sync_loop is not None, "sync_loop missing"

    # Config values accessible via injected qbit
    assert ctx.core.qbit.rpc_url is not None
    assert ctx.core.qbit.save_path is not None


def test_build_runtime_uses_configured_qbit_sync_interval(monkeypatch):
    import magnet_harvester.assembly as assembly_module

    monkeypatch.setattr(assembly_module.settings, "ARIA2_SYNC_INTERVAL", 7.5, raising=False)

    runtime = assembly_module.build_runtime()

    assert runtime.sync_loop._backoff.next_delay() == 7.5


@pytest.mark.parametrize(
    ("backend_name", "backend_type"),
    [("sqlite", "SQLiteItemStore"), ("memory", "InMemoryItemStore")],
)
def test_build_runtime_uses_configured_store_backend(
    monkeypatch, tmp_path, backend_name, backend_type
):
    import magnet_harvester.assembly as assembly_module
    import magnet_harvester.store as store_module
    from magnet_harvester.config import Settings

    monkeypatch.setattr(
        assembly_module,
        "settings",
        Settings(STORE_BACKEND=backend_name, STORE_DB_PATH=str(tmp_path / "items.db")),
    )

    runtime = assembly_module.build_runtime()

    assert isinstance(runtime.ctx.core.store._backend, getattr(store_module, backend_type))


def test_build_store_rejects_unknown_backend(monkeypatch):
    import magnet_harvester.assembly as assembly_module

    monkeypatch.setattr(assembly_module.settings, "STORE_BACKEND", "postgres", raising=False)

    with pytest.raises(ValueError, match="STORE_BACKEND"):
        assembly_module._build_store()
