from __future__ import annotations

import asyncio
import dataclasses
import sys
from types import SimpleNamespace

import pytest

from magnet_harvester.config import Aria2Config, Settings
from magnet_harvester.context.app_context import QBitReplacementTarget, QBitRuntime
from magnet_harvester.services.observability import ObservabilitySnapshot


@pytest.mark.parametrize(
    "url,canonical",
    [
        ("HTTP://NAS:80/", "http://nas/jsonrpc"),
        ("https://NAS:443/jsonrpc/", "https://nas/jsonrpc"),
        ("http://[2001:db8::1]:80/", "http://[2001:db8::1]/jsonrpc"),
        ("http://NAS:6800/jsonrpc", "http://nas:6800/jsonrpc"),
    ],
)
def test_bridge_configuration_normalization_is_idempotent(url, canonical):
    settings = Settings(_env_file=None)
    config = settings.build_aria2_config(rpc_url=url, secret="rpc", save_path="/vol1/")
    config.validate()
    assert config.rpc_url == canonical
    assert config.save_path == "/vol1/"


def test_bridge_configuration_roundtrips_through_env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("LOG_LEVEL=INFO\n")
    settings = Settings(_env_file=path, STORE_DB_PATH=str(tmp_path / "items.db"))
    assert settings.aria2.rpc_url == ""
    assert settings.aria2.secret == ""
    candidate = settings.build_aria2_config(
        rpc_url=" http://nas:6800/ ", secret="rpc-secret", save_path="/vol3/1000/Download"
    )
    assert candidate.rpc_url == "http://nas:6800/jsonrpc"
    assert candidate.state_db_path == str(tmp_path / "items.db")
    settings.persist_aria2_config(candidate)
    settings.commit_aria2_config(candidate)
    loaded = Settings(_env_file=path)
    assert loaded.aria2.rpc_url == candidate.rpc_url
    assert loaded.aria2.secret == "rpc-secret"
    assert loaded.aria2.save_path == "/vol3/1000/Download"
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600
    assert settings.build_aria2_config(rpc_url="http://new:6800").secret == "rpc-secret"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "file:///tmp/socket",
        "http://",
        "http://nas:invalid",
        "http://user:secret@nas",
        "http://nas/jsonrpc?token=secret",
        "http://nas/#secret",
        "http://nas:70000",
    ],
)
def test_bridge_config_rejects_unsafe_endpoint_without_echoing_secrets(url):
    settings = Settings(_env_file=None)
    with pytest.raises(ValueError) as error:
        settings.build_aria2_config(rpc_url=url, secret="secret")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "path", ["/downloads", "../电影", "/vol3/../etc", "/vol3/x/../../etc", "/vol3/x\\y"]
)
def test_bridge_config_requires_native_nas_path(path):
    settings = Settings(_env_file=None)
    with pytest.raises(ValueError):
        settings.build_aria2_config(rpc_url="http://nas:6800", secret="rpc", save_path=path)


def test_bridge_config_requires_secret_and_preserves_omitted_secret():
    settings = Settings(
        _env_file=None, ARIA2_RPC_URL="http://nas:6800/jsonrpc", ARIA2_SECRET="existing"
    )
    assert settings.build_aria2_config().secret == "existing"
    with pytest.raises(ValueError):
        settings.build_aria2_config(secret="")


class Client:
    def __init__(self, config):
        self.config = config
        self.closed = False

    async def ping(self):
        return True

    async def close(self):
        self.closed = True


async def test_bridge_runtime_rollback_restores_file_settings_and_clients(tmp_path):
    path = tmp_path / ".env"
    settings = Settings(
        _env_file=path, ARIA2_RPC_URL="http://old:6800/jsonrpc", ARIA2_SECRET="old-secret"
    )
    settings.persist_aria2_config(settings.aria2)
    old = Client(settings.aria2)
    clients = []

    def factory(config):
        client = Client(config)
        clients.append(client)
        return client

    class Sync:
        async def replace_qbit_client(self, client):
            if client is not old:
                raise RuntimeError("sync failed")

    target = QBitReplacementTarget(qbit=old, qbit_sync=Sync())
    runtime = QBitRuntime(target=target, settings=settings, client_factory=factory)
    with pytest.raises(RuntimeError, match="sync failed"):
        await runtime.replace_aria2_config(
            rpc_url="http://new:6800", secret="new-secret", save_path=""
        )
    assert target.qbit is old
    assert not old.closed
    assert clients[0].closed
    assert Settings(_env_file=path).aria2.rpc_url == old.config.rpc_url
    assert settings.aria2.secret == "old-secret"


async def test_cancellation_during_old_client_cleanup_keeps_committed_candidate(tmp_path):
    from magnet_harvester.utils.bg_tasks import BGTaskManager

    path = tmp_path / ".env"
    settings = Settings(
        _env_file=path, ARIA2_RPC_URL="http://old:6800/jsonrpc", ARIA2_SECRET="old-secret"
    )
    settings.persist_aria2_config(settings.aria2)
    closing = asyncio.Event()

    class SlowCloseClient(Client):
        async def close(self):
            closing.set()
            await asyncio.Event().wait()

    old = SlowCloseClient(settings.aria2)
    target = QBitReplacementTarget(qbit=old)
    runtime = QBitRuntime(target=target, settings=settings, client_factory=Client)
    task = BGTaskManager.spawn(
        runtime.replace_aria2_config(rpc_url="http://new:6800", secret="new-secret", save_path="")
    )
    await closing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert target.qbit is not old
    assert not target.qbit.closed
    assert target.qbit.config.rpc_url == settings.aria2.rpc_url == "http://new:6800/jsonrpc"
    assert Settings(_env_file=path).aria2.secret == "new-secret"


@pytest.mark.parametrize("failure", [RuntimeError("probe failed"), asyncio.CancelledError()])
async def test_bridge_runtime_closes_candidate_if_probe_raises(tmp_path, failure):
    settings = Settings(_env_file=tmp_path / ".env")
    clients = []

    class FailingClient(Client):
        async def ping(self):
            raise failure

    def factory(config):
        client = FailingClient(config)
        clients.append(client)
        return client

    runtime = QBitRuntime(target=QBitReplacementTarget(), settings=settings, client_factory=factory)
    with pytest.raises(type(failure)):
        await runtime.replace_aria2_config(rpc_url="http://nas:6800", secret="rpc", save_path="")
    assert clients[0].closed
    assert not settings.config_file.exists()


async def test_bridge_config_read_never_returns_secret(monkeypatch):
    from magnet_harvester.api import routes

    monkeypatch.setattr(
        routes,
        "settings",
        SimpleNamespace(
            ARIA2_RPC_URL="http://nas:6800/jsonrpc", ARIA2_SECRET="top-secret", ARIA2_SAVE_PATH=""
        ),
    )
    assert await routes.get_config() == {
        "aria2_rpc_url": "http://nas:6800/jsonrpc",
        "aria2_secret_configured": True,
        "aria2_save_path": "",
    }


# ── 热替换通用边界（原 test_qbit_runtime_config.py 中仍适用于 aria2 的用例） ──


class _FakeClient:
    def __init__(self, config: Aria2Config):
        self.config = config
        self.ping_ok = True
        self.closed = False

    async def ping(self) -> bool:
        return self.ping_ok

    async def close(self) -> None:
        self.closed = True


class _FakeSettings:
    """只实现热替换用到的三个配置方法。"""

    def __init__(self, *, persist_raise: Exception | None = None):
        self.persisted: list[Aria2Config] = []
        self.committed: list[Aria2Config] = []
        self.persist_raise = persist_raise

    def build_aria2_config(self, rpc_url, secret, save_path):
        candidate = Aria2Config(rpc_url=rpc_url, secret=secret, save_path=save_path or "")
        candidate.validate()
        return candidate

    def persist_aria2_config(self, config):
        if self.persist_raise is not None:
            raise self.persist_raise
        self.persisted.append(config)

    def commit_aria2_config(self, config):
        self.committed.append(config)


class _FakePipeline:
    def __init__(self):
        self.replaced = None

    def replace_download_phase(self, client):
        self.replaced = client


class _FakeSync:
    def __init__(self):
        self.qbit = None

    async def replace_qbit_client(self, client):
        self.qbit = client


class _FakeClassifier:
    def get_cache_stats(self):
        return {}


def test_bridge_runtime_owns_one_replacement_transaction():
    fields = QBitRuntime.__dataclass_fields__

    assert "transaction_lock" in fields
    assert "target" in fields
    assert fields["client_factory"].default is dataclasses.MISSING
    assert "config_lock" not in fields
    assert "ctx" not in fields


async def test_bridge_runtime_rejects_invalid_input_before_creating_client():
    created = []

    def factory(config):
        client = _FakeClient(config)
        created.append(client)
        return client

    runtime = QBitRuntime(
        target=QBitReplacementTarget(),
        settings=Settings(_env_file=None),
        client_factory=factory,
    )
    with pytest.raises(ValueError):
        await runtime.replace_aria2_config(rpc_url="not-a-url", secret="rpc", save_path="")
    assert created == []


async def test_bridge_runtime_returns_failed_when_ping_fails():
    class OfflineClient(_FakeClient):
        def __init__(self, config):
            super().__init__(config)
            self.ping_ok = False

    settings = _FakeSettings()
    runtime = QBitRuntime(
        target=QBitReplacementTarget(), settings=settings, client_factory=OfflineClient
    )
    result = await runtime.replace_aria2_config(
        rpc_url="http://offline:6800", secret="rpc", save_path=""
    )

    assert result == {"status": "failed", "connected": False}
    assert settings.persisted == []
    assert settings.committed == []


async def test_bridge_runtime_closes_new_client_on_ping_failure():
    created = []

    class OfflineClient(_FakeClient):
        def __init__(self, config):
            super().__init__(config)
            self.ping_ok = False
            created.append(self)

    runtime = QBitRuntime(
        target=QBitReplacementTarget(),
        settings=_FakeSettings(),
        client_factory=OfflineClient,
    )
    await runtime.replace_aria2_config(rpc_url="http://offline:6800", secret="rpc", save_path="")

    assert len(created) == 1
    assert created[0].closed is True


async def test_bridge_runtime_raises_and_closes_client_on_persist_failure():
    created = []

    class TrackedClient(_FakeClient):
        def __init__(self, config):
            super().__init__(config)
            created.append(self)

    old = _FakeClient(Aria2Config(rpc_url="http://old:6800", secret="old"))
    settings = _FakeSettings(persist_raise=OSError("disk full"))
    target = QBitReplacementTarget(qbit=old)
    runtime = QBitRuntime(target=target, settings=settings, client_factory=TrackedClient)

    with pytest.raises(OSError, match="disk full"):
        await runtime.replace_aria2_config(rpc_url="http://new:6800", secret="new", save_path="")

    assert target.qbit is old
    assert old.closed is False
    assert settings.persisted == []
    assert settings.committed == []
    assert len(created) == 1
    assert created[0].closed is True


async def test_bridge_runtime_replaces_dependents_and_commits_on_success():
    old = _FakeClient(Aria2Config(rpc_url="http://old:6800", secret="old"))
    settings = _FakeSettings()
    pipeline = _FakePipeline()
    sync = _FakeSync()
    target = QBitReplacementTarget(qbit=old, pipeline=pipeline, qbit_sync=sync)
    runtime = QBitRuntime(target=target, settings=settings, client_factory=_FakeClient)

    result = await runtime.replace_aria2_config(
        rpc_url="http://new:6800", secret="rpc", save_path=""
    )

    assert result == {"status": "ok", "connected": True}
    assert target.qbit is not old
    assert target.qbit.config.rpc_url == "http://new:6800/jsonrpc"
    assert pipeline.replaced is target.qbit
    assert sync.qbit is target.qbit
    assert old.closed is True
    assert settings.persisted == [target.qbit.config]
    assert settings.committed == [target.qbit.config]


async def test_bridge_runtime_refreshes_observability_client():
    old = _FakeClient(Aria2Config(rpc_url="http://old:6800", secret="old"))
    old.ping_ok = False
    observability = ObservabilitySnapshot(store=None, qbit=old, classifier=_FakeClassifier())
    runtime = QBitRuntime(
        target=QBitReplacementTarget(qbit=old, observability=observability),
        settings=_FakeSettings(),
        client_factory=_FakeClient,
    )

    assert (await observability.health())["qbittorrent"] is False
    await runtime.replace_aria2_config(rpc_url="http://new:6800", secret="rpc", save_path="")
    assert (await observability.health())["qbittorrent"] is True


async def test_bridge_runtime_rollback_persists_new_then_old_and_commits_old():
    old_config = Aria2Config(rpc_url="http://old:6800", secret="old")
    old = _FakeClient(old_config)
    created = []

    class TrackedClient(_FakeClient):
        def __init__(self, config):
            super().__init__(config)
            created.append(self)

    class FailingSync:
        async def replace_qbit_client(self, client):
            raise RuntimeError("sync failed")

    settings = _FakeSettings()
    target = QBitReplacementTarget(qbit=old, qbit_sync=FailingSync())
    runtime = QBitRuntime(target=target, settings=settings, client_factory=TrackedClient)

    with pytest.raises(RuntimeError, match="sync failed"):
        await runtime.replace_aria2_config(rpc_url="http://new:6800", secret="new", save_path="")

    assert target.qbit is old
    assert created[0].closed is True
    assert [config.rpc_url for config in settings.persisted] == [
        "http://new:6800/jsonrpc",
        old_config.rpc_url,
    ]
    assert settings.committed == [old_config]


async def test_bridge_runtime_rolls_back_when_runtime_swap_is_cancelled():
    from magnet_harvester.utils.bg_tasks import BGTaskManager

    old_config = Aria2Config(rpc_url="http://old:6800", secret="old")
    old = _FakeClient(old_config)
    created = []
    swap_started = asyncio.Event()

    class TrackedClient(_FakeClient):
        def __init__(self, config):
            super().__init__(config)
            created.append(self)

    class BlockingSync:
        def __init__(self):
            self.qbit = old

        async def replace_qbit_client(self, client):
            if client is not old:
                swap_started.set()
                await asyncio.Event().wait()
            self.qbit = client

    sync = BlockingSync()
    settings = _FakeSettings()
    target = QBitReplacementTarget(qbit=old, qbit_sync=sync)
    runtime = QBitRuntime(target=target, settings=settings, client_factory=TrackedClient)
    task = BGTaskManager.spawn(
        runtime.replace_aria2_config(rpc_url="http://new:6800", secret="new", save_path="")
    )
    await swap_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert target.qbit is old
    assert sync.qbit is old
    assert old.closed is False
    assert created[0].closed is True
    assert [config.rpc_url for config in settings.persisted] == [
        "http://new:6800/jsonrpc",
        old_config.rpc_url,
    ]
    assert settings.committed == [old_config]


async def test_bridge_runtime_serializes_concurrent_replacements():
    class SlowClient(_FakeClient):
        active_pings = 0
        max_active_pings = 0

        async def ping(self) -> bool:
            type(self).active_pings += 1
            type(self).max_active_pings = max(type(self).max_active_pings, type(self).active_pings)
            try:
                await asyncio.sleep(0.01)
                return True
            finally:
                type(self).active_pings -= 1

    settings = _FakeSettings()
    runtime = QBitRuntime(
        target=QBitReplacementTarget(), settings=settings, client_factory=SlowClient
    )

    results = await asyncio.gather(
        runtime.replace_aria2_config(rpc_url="http://one:6800", secret="rpc", save_path=""),
        runtime.replace_aria2_config(rpc_url="http://two:6800", secret="rpc", save_path=""),
    )

    assert results == [
        {"status": "ok", "connected": True},
        {"status": "ok", "connected": True},
    ]
    assert SlowClient.max_active_pings == 1
    assert [config.rpc_url for config in settings.persisted] == [
        "http://one:6800/jsonrpc",
        "http://two:6800/jsonrpc",
    ]


async def test_bridge_runtime_tolerates_old_client_close_failure():
    class BrokenCloseClient(_FakeClient):
        async def close(self) -> None:
            raise RuntimeError("close failed")

    old = BrokenCloseClient(Aria2Config(rpc_url="http://old:6800", secret="old"))
    target = QBitReplacementTarget(qbit=old)
    runtime = QBitRuntime(target=target, settings=_FakeSettings(), client_factory=_FakeClient)

    result = await runtime.replace_aria2_config(
        rpc_url="http://new:6800", secret="rpc", save_path=""
    )

    assert result == {"status": "ok", "connected": True}
    assert target.qbit is not old
