"""WebSocket API Key authentication tests.

协议（与 REST 共用一把 key，但用帧而不是 URL 传，避免 key 落进访问日志）：

1. 连接建立（accept）后服务端先发 ``{"type":"hello","auth_required":bool}``，
   不含任何凭据；界面据此显示"服务端已启用鉴权 / 未启用"。
2. 服务端启用鉴权时，凭据只能来自握手后的第一帧
   ``{"type":"auth","api_key":"..."}``；查询串里的 key 一律不读（进了 URL
   就已经泄露，不能奖励这种写法）。
3. 凭据缺失/错误：close code 4401，reason 明确是 ``api_key_missing`` 还是
   ``api_key_invalid``——浏览器能据此把原因说给用户，而不是只看到 1006。
4. 任何日志都不得出现 key 明文。
"""

from __future__ import annotations

import asyncio
import json
import logging
import warnings

import pytest
from starlette.exceptions import StarletteDeprecationWarning

warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated.*",
    category=StarletteDeprecationWarning,
)

from starlette.testclient import TestClient  # noqa: E402
from fastapi import WebSocketDisconnect  # noqa: E402

from tests.fixtures import make_test_app  # noqa: E402

SECRET = "unit-test-key-ws"
# 构造而非字面量，避免被仓库的凭据扫描误判
BAD_KEY = "wrong" + "-k"


@pytest.fixture
def app_ctx(monkeypatch):
    """Create test app and yield (app, ctx) with cleanup.

    这一组锁的是 strict（必须 key）语义；N23 默认的 trusted 直连见
    tests/test_auth_trust_model.py。
    """
    from magnet_harvester.config import settings

    monkeypatch.setattr(settings, "AUTH_MODE", "strict")
    app, ctx, _ = make_test_app()
    yield app, ctx
    if ctx.runtime.bg_manager:
        try:
            loop = asyncio.new_event_loop()
            loop.run_until_complete(ctx.runtime.bg_manager.shutdown())
            loop.close()
        except Exception:
            pass


def _hello(ws) -> dict:
    payload = json.loads(ws.receive_text())
    assert payload["type"] == "hello"
    return payload


def _init(ws) -> dict:
    payload = json.loads(ws.receive_text())
    assert payload["type"] == "init"
    return payload


def _connect_expect_close(client, url, *, payload=None):
    """连接后等待服务端关闭，返回 (code, reason)。"""
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(url) as ws:
            if payload is not None:
                ws.send_text(json.dumps(payload))
            ws.receive_text()
    return exc.value.code, exc.value.reason


def test_ws_strict_without_key_fails_closed(app_ctx, monkeypatch):
    """AUTH_MODE=strict 且未配置 API_KEY 时，/ws 必须 fail-closed（4401 auth_not_configured）。"""
    from magnet_harvester.config import settings

    monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", False)
    app, ctx = app_ctx
    assert not ctx.runtime.api_key

    client = TestClient(app)
    code, reason = _connect_expect_close(client, "/ws")
    assert code == 4401
    assert reason == "auth_not_configured"


def test_ws_hello_says_auth_disabled_when_explicit_dev_flag_set(app_ctx, monkeypatch):
    """strict 下仅显式开启 ALLOW_INSECURE_WRITE_API=True 才放行无 key 连接。"""
    from magnet_harvester.config import settings

    monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", True)
    app, ctx = app_ctx
    assert not ctx.runtime.api_key

    client = TestClient(app)
    with client.websocket_connect("/ws") as ws:
        hello = _hello(ws)
        assert hello["auth_required"] is False
        assert _init(ws)["type"] == "init"


def test_ws_rejects_without_key_when_auth_enabled(app_ctx):
    """配置 API_KEY 后，无 key 的连接被拒绝，且原因写明"没带 key"。"""
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET

    client = TestClient(app)
    # 新客户端连上后会立刻发一帧（值为空也算"带了"，只是没值）
    code, reason = _connect_expect_close(client, "/ws", payload={"type": "auth", "api_key": ""})
    assert code == 4401
    assert reason == "api_key_missing"


def test_ws_never_reads_key_from_query_string(app_ctx):
    """查询串里的 key 一律不读：即使值正确也按「没带」拒绝。

    key 进了 URL 就已经落进代理/访问日志，服务端接受它等于奖励泄露；
    页面只走首帧，这条把旧通道永久关掉。
    """
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET

    client = TestClient(app)
    code, reason = _connect_expect_close(client, f"/ws?api_key={SECRET}")
    assert code == 4401
    assert reason == "api_key_missing"


def test_ws_accepts_first_frame_auth_without_key_in_url(app_ctx):
    """新客户端：key 不进 URL，握手后第一帧认证；URL 里没有任何凭据。"""
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET

    client = TestClient(app)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "auth", "api_key": SECRET}))
        assert _hello(ws)["auth_required"] is True
        assert _init(ws)["type"] == "init"


def test_ws_rejects_wrong_first_frame_auth(app_ctx):
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET

    client = TestClient(app)
    code, reason = _connect_expect_close(
        client, "/ws", payload={"type": "auth", "api_key": BAD_KEY}
    )
    assert code == 4401
    assert reason == "api_key_invalid"


def test_ws_key_whitespace_tolerance_matches_rest(app_ctx):
    """与 REST 认证一致：两侧空白被 strip 后比较。"""
    app, ctx = app_ctx
    ctx.runtime.api_key = f"  {SECRET}  "

    client = TestClient(app)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "auth", "api_key": SECRET}))
        assert _hello(ws)["type"] == "hello"


def test_ws_whitespace_only_key_fails_closed_like_rest(app_ctx, monkeypatch):
    """与 REST 一致：strict 下仅空白的 key 视同未配置，默认 fail-closed（4401）。"""
    from magnet_harvester.config import settings

    monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", False)
    app, ctx = app_ctx
    ctx.runtime.api_key = "   "

    client = TestClient(app)
    code, reason = _connect_expect_close(client, "/ws")
    assert code == 4401
    assert reason == "auth_not_configured"

    monkeypatch.setattr(settings, "ALLOW_INSECURE_WRITE_API", True)
    with client.websocket_connect("/ws") as ws:
        assert _hello(ws)["auth_required"] is False


def test_ws_auth_failure_never_logs_the_key(app_ctx, caplog):
    """鉴权失败只记原因，不记 key 明文。"""
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET

    client = TestClient(app)
    with caplog.at_level(logging.DEBUG):
        code, _ = _connect_expect_close(client, "/ws", payload={"type": "auth", "api_key": BAD_KEY})
    assert code == 4401
    assert SECRET not in caplog.text


def test_ws_strict_auth_failure_rate_limited(app_ctx, monkeypatch):
    """BE-5: /ws 连续鉴权失败复用滑动窗口限流，超限返回 4429 auth_rate_limited。"""
    from limits import RateLimitItemPerMinute

    from magnet_harvester.utils import auth as auth_mod

    monkeypatch.setattr(auth_mod, "_AUTH_FAIL_LIMIT", RateLimitItemPerMinute(3))
    auth_mod.reset_auth_rate_limiter()
    try:
        app, ctx = app_ctx
        ctx.runtime.api_key = SECRET
        client = TestClient(app)

        for _ in range(3):
            code, reason = _connect_expect_close(
                client, "/ws", payload={"type": "auth", "api_key": BAD_KEY}
            )
            assert code == 4401
            assert reason == "api_key_invalid"

        code, reason = _connect_expect_close(
            client, "/ws", payload={"type": "auth", "api_key": BAD_KEY}
        )
        assert code == 4429
        assert reason == "auth_rate_limited"
    finally:
        auth_mod.reset_auth_rate_limiter()


def test_ws_preauth_connection_cap_enforced_before_accept(app_ctx):
    """BE-5: 超过 max_connections 时，握手/认证前即拒绝新连接，不进入 8s 首帧等待。"""
    app, ctx = app_ctx
    ctx.runtime.api_key = SECRET
    broadcaster = ctx.app_services.broadcaster
    broadcaster._max_connections = 1

    # 模拟已有 1 个预认证连接占用槽位
    assert broadcaster.try_acquire_preauth() is True
    try:
        client = TestClient(app)
        code, reason = _connect_expect_close(client, "/ws")
        assert code == 1013
        assert reason == "too many connections"
    finally:
        broadcaster.release_preauth()
