"""请求入口的安全护栏：拆分独立的 HostGuardMiddleware 与 OriginGuardMiddleware。

精确 Starlette LIFO 注册顺序（由内向外）：
1. ``OriginGuardMiddleware``（最内，放行 CORSMiddleware 处理预检并在 401/错误响应附带 ACAO）
2. ``CORSMiddleware``（中）
3. ``HostGuardMiddleware``（次外，覆盖全部 HTTP 含 OPTIONS 预检与 WS，防 DNS rebinding）
4. ``SecurityHeadersMiddleware``（最外，确保全部响应含 403/404 均携带严格 CSP）
"""

from __future__ import annotations

from functools import lru_cache

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from magnet_harvester.config import settings
from magnet_harvester.utils.auth import (
    SAFE_METHODS,
    cross_origin_payload,
    host_allowed,
    host_block_payload,
    origin_allowed,
)


@lru_cache(maxsize=8)
def _build_proxy_delegate(app: ASGIApp, trusted_raw: str) -> ProxyHeadersMiddleware:
    hosts = [item.strip() for item in trusted_raw.split(",") if item.strip()]
    return ProxyHeadersMiddleware(app, trusted_hosts=hosts)


class TrustedProxyHeadersMiddleware:
    """按 settings.TRUSTED_PROXY_IPS 动态启用从右向左剥离的受信反代头解析（兼容 run.py 与 uvicorn CLI）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        raw = str(getattr(settings, "TRUSTED_PROXY_IPS", "") or "").strip()
        if not raw or raw == "*":
            await self.app(scope, receive, send)
            return
        delegate = _build_proxy_delegate(self.app, raw)
        await delegate(scope, receive, send)


class HostGuardMiddleware:
    """在进入路由与 CORS 预检前拒绝不可信 Host（覆盖全部 HTTP 含 OPTIONS 与 WS）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if not host_allowed(headers.get("host")):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            response = JSONResponse(host_block_payload(), status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


class OriginGuardMiddleware:
    """拒绝浏览器发起的跨源写请求与跨源 WebSocket 握手（CSRF 防护）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        method = str(scope.get("method") or "").upper()
        if (scope["type"] == "websocket" or method not in SAFE_METHODS) and not origin_allowed(
            headers, str(scope.get("scheme") or "http")
        ):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            response = JSONResponse(cross_origin_payload(), status_code=403)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


# 严格 CSP：全部脚本、样式、事件委托均已外置为静态资产，无任何内联脚本或样式。
_SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self' ws: wss:; "
        "form-action 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


class SecurityHeadersMiddleware:
    """给所有 HTTP 响应补基线安全头；WS 握手不经过这里。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


def install_security_headers(app) -> None:
    """装上安全响应头；重复调用安全。"""
    if getattr(app.state, "security_headers_installed", False):
        return
    app.add_middleware(SecurityHeadersMiddleware)
    app.state.security_headers_installed = True


def install_origin_guard(app) -> None:
    """装上跨源写/WS 护栏；重复调用安全。"""
    if getattr(app.state, "origin_guard_installed", False):
        return
    app.add_middleware(OriginGuardMiddleware)
    app.state.origin_guard_installed = True


def install_host_guard(app) -> None:
    """装上 Host 护栏；重复调用安全。"""
    if getattr(app.state, "host_guard_installed", False):
        return
    app.add_middleware(HostGuardMiddleware)
    app.state.host_guard_installed = True


def install_proxy_headers(app) -> None:
    """最外层安装受控反向代理头解析中间件；未配置 TRUSTED_PROXY_IPS 时零开销透传。"""
    if getattr(app.state, "proxy_headers_installed", False):
        return
    app.add_middleware(TrustedProxyHeadersMiddleware)
    app.state.proxy_headers_installed = True


def install_security_guard(app) -> None:
    """装上完整入口护栏（先 Origin 后 Host）；重复调用安全。"""
    install_origin_guard(app)
    install_host_guard(app)
    app.state.security_guard_installed = True
