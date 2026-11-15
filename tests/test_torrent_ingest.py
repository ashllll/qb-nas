"""通用 torrent 入口：解析、分类、安全取回、提交契约。"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from magnet_harvester.magnet_parser import parse_magnet
from tests.fixtures import asgi_client
from tests.test_ingest_api import API_KEY, make_app
from tests.test_ingest_service import build

INFO = b"d6:lengthi1e4:name15:Example & Linux12:piece lengthi16384e6:pieces20:01234567890123456789e"
TORRENT = b"d4:info" + INFO + b"e"
HASH = hashlib.sha1(INFO).hexdigest().upper()


def test_magnet_name_is_decoded_once() -> None:
    parsed = parse_magnet(f"magnet:?xt=urn:btih:{HASH}&dn=Example%20%26%20Linux%2520%23")
    assert parsed is not None
    assert parsed["name"] == "Example & Linux%20#"


@pytest.mark.asyncio
async def test_torrent_bytes_classify_and_dedupe(tmp_path) -> None:
    service, store, _jobs, _bus = build(tmp_path)
    first = await service.ingest_torrent_bytes(TORRENT, source="ui")
    assert first["status"] == "accepted"
    assert first["item_id"] == HASH
    item = await store.get(HASH)
    assert item.name == "Example & Linux"
    assert item.category and item.save_path
    assert item.magnet.startswith("magnet:?xt=urn:btih:")
    assert (await service.ingest_torrent_bytes(TORRENT))["status"] == "duplicate"
    assert (await service.ingest_torrent_bytes(b"not a torrent"))["status"] == "rejected"


def test_raw_upload_and_download_contract(tmp_path) -> None:
    app, ctx = make_app(tmp_path)
    download = AsyncMock(return_value={"status": "started", "count": 1, "skipped": 0})
    ctx.app_services.action_executor = SimpleNamespace(download=download)
    with asgi_client(app) as client:
        response = client.post(
            "/api/v1/ingest/torrent?auto_download=true",
            content=TORRENT,
            headers={"X-API-Key": API_KEY, "Content-Type": "application/x-bittorrent"},
        )
    assert response.status_code == 200, response.text
    assert response.json()["item_id"] == HASH
    assert response.json()["download"]["status"] == "started"
    download.assert_awaited_once_with([HASH])


def test_upload_rejects_bad_or_oversized_data_and_auth(tmp_path, monkeypatch) -> None:
    from magnet_harvester.config import settings

    monkeypatch.setattr(settings, "AUTH_MODE", "strict")
    app, _ctx = make_app(tmp_path)
    with asgi_client(app) as client:
        assert client.post("/api/v1/ingest/torrent", content=TORRENT).status_code == 401
        assert (
            client.post(
                "/api/v1/ingest/torrent", content=b"bad", headers={"X-API-Key": API_KEY}
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/ingest/torrent",
                content=b"x" * (4 * 1024 * 1024 + 1),
                headers={"X-API-Key": API_KEY},
            ).status_code
            == 413
        )


@pytest.mark.asyncio
async def test_torrent_url_redirect_admission_and_limit(tmp_path, monkeypatch) -> None:
    from magnet_harvester.services import ingest as module

    service, _store, _jobs, _bus = build(tmp_path)
    requested = []

    async def admit(self, url):
        if "127.0.0.1" in url:
            raise module.URLValidationError("private address")
        return url

    def respond(request):
        requested.append(str(request.url))
        if request.url.path == "/private":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        if request.url.path == "/big":
            return httpx.Response(200, content=b"x" * (4 * 1024 * 1024 + 1))
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "/file"})
        return httpx.Response(200, content=TORRENT)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(module.CrawlTargetAdmission, "admit", admit)
    monkeypatch.setattr(
        module.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = await service.ingest_torrent_url("https://example.com/redirect")
    assert result["item_id"] == HASH
    assert requested == ["https://example.com/redirect", "https://example.com/file"]
    assert (await service.ingest_torrent_url("https://example.com/private"))["ok"] is False
    assert requested[-1] == "https://example.com/private"
    assert (await service.ingest_torrent_url("https://example.com/big"))["ok"] is False
