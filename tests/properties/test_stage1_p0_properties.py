"""Stage 1（P0 紧急止血）全量属性测试（Hypothesis）。

每一个 P0 缺陷都以不变量属性测试固化，防止任何后续重构或新特性回归：
- P0-1: strict 模式未配 API_KEY 时 /ws 必须 fail-closed（4401），绝不降级放行
- P0-2: SQLite 含任意数量与位置的损坏行时，Keyset 分页与 WS 快照必须有限步收敛
- P0-3: QBitSyncLoop 任意大连续失败次数绝不 OverflowError，退避恒有界且热替换立即复位
- P0-4: Playwright 30x SSRF 逐跳拦截、跨源凭据剥离、301/302/303 降级、WS 拦截、5 MiB 流式上限、TTLCache 封顶
- P0-5: 后端 detail_url 净化不丢行、前端零 innerHTML/内联事件/内联脚本与完整严格 CSP
- P0-6/P0-7/P0-8: Mac Agent 源码安全不变量（SMAppService / 无 Shell 卸载 / actor 隔离 / 原串 range）
- P0-9: auto-merge.yml 彻底移除且 CODEOWNERS 覆盖高危路径
- P0-10: deploy/uninstall.sh 对任意斜杠重复、.. 遍历、系统目录与卷根恒拒绝
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from starlette.websockets import WebSocketDisconnect

from magnet_harvester.api import websocket as ws_mod
from magnet_harvester.api.security import SecurityHeadersMiddleware
from magnet_harvester.api.websocket import WSBroadcaster
from magnet_harvester.api.websocket import router as ws_router
from magnet_harvester.bus import NullBus
from magnet_harvester.config import CrawlerConfig, Settings
from magnet_harvester.models import MagnetItem
from magnet_harvester.page_fetch import (
    _MAX_PAGE_BYTES,
    FailureReason,
    PageFetcher,
    _prepare_redirect_request,
)
from magnet_harvester.services.qbit_sync import QBitSyncLoop, SyncBackoffPolicy
from magnet_harvester.store import InMemoryItemStore, SQLiteItemStore
from magnet_harvester.utils import auth as auth_mod
from magnet_harvester.utils.auth import resolve_auth
from magnet_harvester.utils.url_validator import (
    sanitize_detail_url,
    validate_crawl_url,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
UNINSTALL_SH = REPO_ROOT / "deploy" / "uninstall.sh"


def _find_bash() -> str | None:
    candidates: list[str] = []
    if sys.platform == "win32":
        for drive in ("E", "C", "D"):
            for rel in ("Git\\bin\\bash.exe", "Program Files\\Git\\bin\\bash.exe"):
                p = Path(f"{drive}:\\{rel}")
                if p.exists():
                    candidates.append(str(p))
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    for c in candidates:
        if "WindowsApps" in c:
            continue
        return c
    return None


def _to_bash_path(path: Path) -> str:
    text = str(path)
    if sys.platform == "win32" and len(text) >= 2 and text[1] == ":":
        return f"/{text[0].lower()}{text[2:].replace(chr(92), '/')}"
    return text


# ─────────────────────────────────────────────────────────────
# P0-1: /ws 在 strict 模式无 API_KEY 时必须 fail-closed
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(
    mode=st.sampled_from(["trusted", "strict"]),
    raw_key=st.one_of(
        st.just(""),
        st.text(alphabet=" \t\r\n", min_size=1, max_size=8),
        st.text(
            alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd")),
            min_size=4,
            max_size=24,
        ),
    ),
    allow_insecure=st.booleans(),
    host=st.sampled_from(["127.0.0.1", "0.0.0.0", "192.168.1.10"]),
)
def test_p0_1_auth_context_ws_fail_closed_property(
    mode: str,
    raw_key: str,
    allow_insecure: bool,
    host: str,
) -> None:
    s = Settings(
        _env_file=None,
        AUTH_MODE=mode,
        API_KEY=raw_key,
        ALLOW_INSECURE_WRITE_API=allow_insecure,
        SERVICE_HOST=host,
    )
    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(settings=s))),
        headers={"host": "127.0.0.1:8899"},
        url=SimpleNamespace(scheme="http"),
    )
    prev_settings = auth_mod.settings
    auth_mod.settings = s
    try:
        ctx = resolve_auth(req)
    finally:
        auth_mod.settings = prev_settings
    has_key = bool(raw_key.strip())
    payload = ctx.as_auth_payload()

    if mode == "strict" and not has_key and not allow_insecure:
        assert ctx.ws_allowed is False
        assert ctx.ws_requires_key is False
        assert ctx.write is False
        assert payload["websocket"] == "closed"
    elif mode == "strict" and has_key:
        assert ctx.ws_allowed is True
        assert ctx.ws_requires_key is True
        assert payload["websocket"] == "first-message"
    else:
        assert ctx.ws_allowed is True
        assert ctx.ws_requires_key is False
        assert payload["websocket"] == "open"


@settings(max_examples=12, deadline=None)
@given(blank_key=st.text(alphabet=" \t\r\n", min_size=0, max_size=10))
def test_p0_1_ws_route_rejects_strict_blank_key_property(blank_key: str) -> None:
    app = FastAPI()
    s = Settings(
        _env_file=None,
        AUTH_MODE="strict",
        API_KEY=blank_key,
        ALLOW_INSECURE_WRITE_API=False,
    )
    ws_mgr = WSBroadcaster(bus=NullBus(), store=None)
    app.state.ctx = SimpleNamespace(
        settings=s,
        app_services=SimpleNamespace(broadcaster=ws_mgr),
    )
    app.include_router(ws_router)

    client = TestClient(app)
    prev_settings = auth_mod.settings
    auth_mod.settings = s
    try:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
        assert exc_info.value.code == 4401
    finally:
        auth_mod.settings = prev_settings


# ─────────────────────────────────────────────────────────────
# P0-2: SQLite 损坏行下 Keyset 分页与 WS 快照有限步收敛
# ─────────────────────────────────────────────────────────────


@settings(max_examples=35, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    valid_count=st.integers(min_value=0, max_value=15),
    corrupt_count=st.integers(min_value=1, max_value=12),
    page_size=st.integers(min_value=1, max_value=6),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_p0_2_ws_snapshot_terminates_over_corrupt_sqlite_rows_property(
    valid_count: int,
    corrupt_count: int,
    page_size: int,
    seed: int,
) -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "items.db"
            store = SQLiteItemStore(db_path)
            try:
                await store.ensure_schema()

                valid_hashes: set[str] = set()
                valid_items = []
                for i in range(valid_count):
                    h = f"{(seed * 31 + i * 7) % 10000:04x}" + f"{i:036x}"
                    valid_hashes.add(h)
                    valid_items.append(
                        MagnetItem(
                            hash=h,
                            magnet=f"magnet:?xt=urn:btih:{h}",
                            name=f"valid-{i}",
                        )
                    )
                await store.add_many(valid_items)

                with closing(sqlite3.connect(db_path)) as conn:
                    for j in range(corrupt_count):
                        ch = f"{(seed * 17 + j * 13 + 3) % 10000:04x}" + f"f{j:035x}"
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO magnet_items
                            (hash, name, magnet, status, progress, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                ch,
                                f"corrupt-{j}",
                                f"magnet:?xt=urn:btih:{ch}",
                                "CORRUPT_INVALID_STATUS",
                                0.0,
                                "",
                                "",
                            ),
                        )
                    conn.commit()

                seen_by_store: list[str] = []
                cursor: str | None = None
                steps = 0
                max_steps = (valid_count + corrupt_count) + 3
                while True:
                    items, next_cursor, raw_count = await store.page_after_hash(cursor, page_size)
                    steps += 1
                    assert steps <= max_steps, "page_after_hash 未能在有限步内收敛"
                    seen_by_store.extend(item.hash for item in items)
                    if next_cursor is not None and cursor is not None:
                        assert next_cursor > cursor, "游标必须严格前进"
                    if raw_count < page_size or next_cursor is None:
                        break
                    cursor = next_cursor
                assert set(seen_by_store) == valid_hashes
                assert len(seen_by_store) == len(valid_hashes)

                sent: list[dict[str, Any]] = []

                class _FakeWS:
                    client_state = None

                    async def send_text(self, text: str) -> None:
                        import json

                        sent.append(json.loads(text))

                ws_mgr = WSBroadcaster(bus=NullBus(), store=store)
                prev_page_size = ws_mod._INIT_PAGE_SIZE
                ws_mod._INIT_PAGE_SIZE = page_size
                try:
                    await ws_mgr.send_init_from_store(_FakeWS())
                finally:
                    ws_mod._INIT_PAGE_SIZE = prev_page_size

                assert sent[-1]["type"] == "init_done"
                delivered_hashes = [
                    it["hash"]
                    for msg in sent
                    if msg["type"] in {"init", "init_page"}
                    for it in msg["items"]
                ]
                assert set(delivered_hashes) == valid_hashes
                assert len(delivered_hashes) == len(valid_hashes)
            finally:
                await store.dispose()

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P0-3: QBitSyncLoop 指数退避永不 OverflowError 且热替换即时复位
# ─────────────────────────────────────────────────────────────


@settings(max_examples=150, deadline=None)
@given(
    failures=st.integers(min_value=0, max_value=10**9),
    base_delay=st.floats(min_value=1e-4, max_value=60.0, allow_nan=False, allow_infinity=False),
    extra_max=st.floats(min_value=0.0, max_value=3600.0, allow_nan=False, allow_infinity=False),
    jitter=st.floats(min_value=0.0, max_value=30.0, allow_nan=False, allow_infinity=False),
)
def test_p0_3_sync_backoff_never_overflows_and_stays_bounded_property(
    failures: int,
    base_delay: float,
    extra_max: float,
    jitter: float,
) -> None:
    max_delay = base_delay + extra_max
    policy = SyncBackoffPolicy(
        base_delay=base_delay,
        max_delay=max_delay,
        failures=failures,
        jitter=jitter,
    )
    delay = policy.next_delay()
    assert math.isfinite(delay)
    assert 0.0 <= delay <= max_delay + 1e-9


@settings(max_examples=15, deadline=None)
@given(initial_failures=st.integers(min_value=50, max_value=10**6))
def test_p0_3_replace_qbit_client_resets_backoff_and_wakes_immediately(
    initial_failures: int,
) -> None:
    async def _run() -> None:
        loop = QBitSyncLoop(
            qbit_client=SimpleNamespace(),
            store=InMemoryItemStore(),
            bus=NullBus(),
            poll_interval=0.05,
        )
        loop._backoff.failures = initial_failures
        loop._sync_cursor = "cursor-stale"
        loop._removed_pending.add("a" * 40)

        new_client = SimpleNamespace()
        await loop.replace_qbit_client(new_client)

        assert loop._backoff.failures == 0
        assert loop._sync_cursor is None
        assert len(loop._removed_pending) == 0
        assert loop._wake_event.is_set()

        # _wait_interruptible 遇到已置位的 _wake_event 应立刻返回 True（不等待超长退避）
        interrupted = await asyncio.wait_for(loop._wait_interruptible(3600.0), timeout=1.0)
        assert interrupted is True

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P0-4: Playwright 30x SSRF / 凭据剥离 / WS 拦截 / 流式上限 / TTLCache
# ─────────────────────────────────────────────────────────────


@settings(max_examples=100, deadline=None)
@given(
    status=st.sampled_from([301, 302, 303, 307, 308]),
    method=st.sampled_from(["GET", "HEAD", "POST", "PUT", "DELETE"]),
    same_origin=st.booleans(),
    secret_header_name=st.sampled_from(
        ["Authorization", "authorization", "Cookie", "COOKIE", "X-API-Key", "Proxy-Authorization"]
    ),
    secret_value=st.text(min_size=1, max_size=30),
    safe_value=st.text(min_size=1, max_size=20),
)
def test_p0_4_prepare_redirect_request_invariants_property(
    status: int,
    method: str,
    same_origin: bool,
    secret_header_name: str,
    secret_value: str,
    safe_value: str,
) -> None:
    from_url = "https://site-a.example/path"
    to_url = "https://site-a.example/next" if same_origin else "https://site-b.example/next"
    headers = {
        secret_header_name: secret_value,
        "Accept": safe_value,
        "Content-Type": "application/json",
        "Content-Length": "12",
    }
    body = b'{"hello":1}' if method in {"POST", "PUT"} else None

    next_method, next_headers, next_body = _prepare_redirect_request(
        status, method, headers, body, from_url, to_url
    )

    lower_keys = {k.lower() for k in next_headers}
    if not same_origin:
        assert secret_header_name.lower() not in lower_keys
        assert "accept" in lower_keys
    else:
        assert secret_header_name.lower() in lower_keys

    should_downgrade = (status == 303 and method not in {"GET", "HEAD"}) or (
        status in {301, 302} and method == "POST"
    )
    if should_downgrade:
        assert next_method == "GET"
        assert next_body is None
        assert "content-type" not in lower_keys
        assert "content-length" not in lower_keys
    else:
        assert next_method == method
        assert next_body == body


@settings(max_examples=40, deadline=None)
@given(
    private_host=st.one_of(
        st.builds(
            lambda b, c, d: f"127.{b}.{c}.{d}",
            st.integers(0, 255),
            st.integers(0, 255),
            st.integers(1, 254),
        ),
        st.builds(
            lambda b, c, d: f"10.{b}.{c}.{d}",
            st.integers(0, 255),
            st.integers(0, 255),
            st.integers(1, 254),
        ),
        st.builds(
            lambda c, d: f"192.168.{c}.{d}",
            st.integers(0, 255),
            st.integers(1, 254),
        ),
        st.just("169.254.169.254"),
        st.just("[::1]"),
    ),
    status=st.sampled_from([301, 302, 303, 307, 308]),
    is_ws=st.booleans(),
)
def test_p0_4_browser_route_blocks_private_redirects_and_ws_property(
    private_host: str,
    status: int,
    is_ws: bool,
) -> None:
    async def _run() -> None:
        class _StrictAdmission:
            async def admit(self, url: str) -> None:
                host = (urlparse(url).hostname or "").lower()
                if host == "public.example":
                    return
                validate_crawl_url(url)

        fetcher = PageFetcher(
            CrawlerConfig(timeout=5, max_retries=0),
            target_admission=_StrictAdmission(),
        )

        # 测试 WebSocket 必被原生 route_web_socket 关闭
        ws_closed: list[bool] = []
        route_handlers: list[Any] = []

        class _FakeContext:
            async def route_web_socket(self, pattern: str, handler: Any) -> None:
                ws_route = SimpleNamespace(
                    url=f"ws://{private_host}/secret",
                    close=lambda: _mark_closed(),
                )

                async def _mark_closed() -> None:
                    ws_closed.append(True)

                await handler(ws_route)

        class _FakePage:
            main_frame = object()

            async def route(self, pattern: str, handler: Any) -> None:
                route_handlers.append(handler)

        nav_state: dict[str, Any] = {
            "in_outer_goto": True,
            "disable_resources": False,
        }
        await fetcher._guard_context_setup(_FakeContext(), _FakePage(), nav_state)

        if is_ws:
            assert ws_closed == [True]

        # 测试主框架 30x 跳转到私网目标必被阻断并写入 ssrf_error
        aborted: list[str] = []
        fulfilled: list[bool] = []

        class _FakeRoute:
            def __init__(self) -> None:
                self.request = SimpleNamespace(
                    url="https://public.example/start",
                    method="GET",
                    headers={},
                    resource_type="document",
                    frame=_FakePage.main_frame,
                    is_navigation_request=lambda: True,
                    post_data=None,
                    post_data_buffer=None,
                )

            async def fetch(self, **kwargs: Any) -> Any:
                assert kwargs.get("max_redirects") == 0
                return SimpleNamespace(
                    status=status,
                    headers={"Location": f"http://{private_host}/admin"},
                )

            async def abort(self, code: str = "failed") -> None:
                aborted.append(code)

            async def fulfill(self, **kwargs: Any) -> None:
                fulfilled.append(True)

            async def continue_(self) -> None:
                fulfilled.append(True)

        await route_handlers[0](_FakeRoute())
        assert aborted == ["blockedbyclient"]
        assert fulfilled == []
        assert "ssrf_error" in nav_state
        assert "pending_redirect" not in nav_state

    asyncio.run(_run())


@settings(max_examples=25, deadline=None)
@given(
    chunk_size=st.integers(min_value=64 * 1024, max_value=512 * 1024),
    extra_bytes=st.integers(min_value=1, max_value=256 * 1024),
)
def test_p0_4_http_streaming_enforces_5mib_cap_property(
    chunk_size: int,
    extra_bytes: int,
) -> None:
    target_total = _MAX_PAGE_BYTES + extra_bytes

    async def _run() -> None:
        chunks_yielded = 0

        class _StreamResp:
            status_code = 200
            headers = {"content-type": "text/html; charset=utf-8"}
            url = "https://public.example/huge"

            async def aiter_content(self):
                nonlocal chunks_yielded
                sent = 0
                while sent < target_total + chunk_size * 4:
                    chunks_yielded += 1
                    sent += chunk_size
                    yield b"a" * chunk_size

        class _StreamCM:
            async def __aenter__(self) -> _StreamResp:
                return _StreamResp()

            async def __aexit__(self, *args: Any) -> None:
                return None

        class _FakeSession:
            def stream(self, method: str, url: str, **kwargs: Any) -> _StreamCM:
                assert kwargs.get("allow_redirects") is False
                return _StreamCM()

        fetcher = PageFetcher(
            CrawlerConfig(timeout=5, max_retries=0),
            http_factory=lambda: _FakeSession(),
        )
        page = await fetcher._http_fetch("https://public.example/huge")
        assert not page.ok
        assert page.reason is FailureReason.HTTP_ERROR
        # 流式读取必须在刚超过 5 MiB 时即刻中断，绝不读完剩余无穷块
        max_expected_chunks = (_MAX_PAGE_BYTES // chunk_size) + 2
        assert chunks_yielded <= max_expected_chunks

    asyncio.run(_run())


@settings(max_examples=25, deadline=None)
@given(origin_count=st.integers(min_value=10, max_value=60))
def test_p0_4_admitted_origins_ttl_cache_bounded_property(origin_count: int) -> None:
    async def _run() -> None:
        from cachetools import TTLCache

        class _AllowAll:
            async def admit(self, url: str) -> None:
                return None

        fetcher = PageFetcher(CrawlerConfig(timeout=5, max_retries=0))
        fetcher._admitted_browser_origins = TTLCache(maxsize=16, ttl=30.0)
        for i in range(origin_count):
            await fetcher._admit_browser_target(_AllowAll(), f"https://host-{i}.example/p")
            assert len(fetcher._admitted_browser_origins) <= 16

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P0-5: detail_url 净化不丢行、前端零内联 XSS 表面与严格 CSP
# ─────────────────────────────────────────────────────────────


@settings(max_examples=120, deadline=None)
@given(
    scheme=st.sampled_from(
        [
            "javascript",
            "JAVASCRIPT",
            "JaVaScRiPt",
            "data",
            "vbscript",
            "file",
            "ftp",
            "chrome",
            "blob",
            "mailto",
        ]
    ),
    payload=st.text(min_size=0, max_size=80),
)
def test_p0_5_sanitize_detail_url_rejects_all_non_http_schemes_property(
    scheme: str,
    payload: str,
) -> None:
    candidate = f"{scheme}:{payload}"
    assert sanitize_detail_url(candidate) is None


@settings(max_examples=100, deadline=None)
@given(raw=st.text(min_size=0, max_size=120))
def test_p0_5_sanitize_detail_url_never_crashes_and_only_outputs_http_property(
    raw: str,
) -> None:
    res = sanitize_detail_url(raw)
    if res is not None:
        assert isinstance(res, str)
        parsed = urlparse(res)
        assert parsed.scheme.lower() in {"http", "https"}
        assert bool(parsed.netloc)


@settings(max_examples=40, deadline=None)
@given(
    bad_url=st.one_of(
        st.just("javascript:alert(1)"),
        st.just("javascript:fetch('/api/clear')"),
        st.just("data:text/html,<script>alert(1)</script>"),
        st.just("vbscript:msgbox(1)"),
        st.text(min_size=1, max_size=40).map(lambda s: f"javascript:{s}"),
    )
)
def test_p0_5_sqlite_read_sanitizes_unsafe_detail_url_without_dropping_row_property(
    bad_url: str,
) -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "items.db"
            store = SQLiteItemStore(db_path)
            try:
                h = "a" * 40
                await store.add(MagnetItem(hash=h, magnet=f"magnet:?xt=urn:btih:{h}", name="demo"))
                with closing(sqlite3.connect(db_path)) as conn:
                    conn.execute(
                        "UPDATE magnet_items SET detail_url = ? WHERE hash = ?",
                        (bad_url, h),
                    )
                    conn.commit()

                loaded = await store.get(h)
                assert loaded is not None, "不安全 detail_url 绝不能丢弃历史数据行"
                assert loaded.detail_url is None
            finally:
                await store.dispose()

    asyncio.run(_run())


def test_p0_5_frontend_zero_xss_surface_and_strict_csp_invariant() -> None:
    html = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "static" / "app.js").read_text(encoding="utf-8")

    # 零内联脚本（只允许外部 src）
    inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
    assert inline_scripts == [], f"发现内联 script: {inline_scripts}"

    # 零内联事件属性（onclick/onchange/onkeydown 等）
    inline_events = re.findall(r"\bon[a-z]+\s*=", html, flags=re.IGNORECASE)
    assert inline_events == [], f"发现内联事件属性: {inline_events}"

    # 零内联 style 属性
    inline_styles = re.findall(r"\bstyle\s*=", html, flags=re.IGNORECASE)
    assert inline_styles == [], f"发现内联 style 属性: {inline_styles}"

    # app.js 零 innerHTML 写入
    assert ".innerHTML" not in app_js

    # 验证安全头发出完整严格 CSP
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/ping")
    async def _ping() -> dict[str, bool]:
        return {"ok": True}

    resp = TestClient(app).get("/ping")
    csp = resp.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert "object-src 'none'" in csp


# ─────────────────────────────────────────────────────────────
# P0-6 / P0-7 / P0-8 / P0-9: Mac Agent & CI 静态安全不变量
# ─────────────────────────────────────────────────────────────


def test_p0_6_7_8_mac_agent_source_security_invariants() -> None:
    installer = (REPO_ROOT / "mac_agent" / "Sources" / "Core" / "Installer.swift").read_text(
        encoding="utf-8"
    )
    launch_agent = (REPO_ROOT / "mac_agent" / "Sources" / "Core" / "LaunchAgent.swift").read_text(
        encoding="utf-8"
    )
    agent_core = (REPO_ROOT / "mac_agent" / "Sources" / "Core" / "AgentCore.swift").read_text(
        encoding="utf-8"
    )
    status_report = (REPO_ROOT / "mac_agent" / "Sources" / "Core" / "StatusReport.swift").read_text(
        encoding="utf-8"
    )
    classifier = (REPO_ROOT / "mac_agent" / "Sources" / "Core" / "Classifier.swift").read_text(
        encoding="utf-8"
    )

    # P0-6: 零 /bin/sh 卸载脚本，改用 SMAppService.agent 与 FileManager.replaceItemAt
    assert "uninstallScript" not in installer
    assert "/bin/sh" not in installer
    assert "replaceItemAt" in installer
    assert "SMAppService.agent" in launch_agent
    assert 'environment["XPC_SERVICE_NAME"] == label' in launch_agent

    # P0-7: actor AgentCore 彻底消除 @unchecked Sendable 与 nonisolated(unsafe) 静态签名
    agent_core_code = "\n".join(
        line for line in agent_core.splitlines() if not line.lstrip().startswith("//")
    )
    status_report_code = "\n".join(
        line for line in status_report.splitlines() if not line.lstrip().startswith("//")
    )
    assert "public actor AgentCore" in agent_core_code
    assert "@unchecked Sendable" not in agent_core_code
    assert "nonisolated(unsafe)" not in status_report_code

    # P0-8: 必须在原串 text 上做 caseInsensitive range，绝不跨串切 Index
    assert 'text.range(of: "magnet:?", options: .caseInsensitive)' in classifier
    assert "lowercased().range" not in classifier


def test_p0_9_auto_merge_deleted_and_codeowners_present() -> None:
    assert not (REPO_ROOT / ".github" / "workflows" / "auto-merge.yml").exists()
    codeowners = (REPO_ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert ".github/" in codeowners
    assert "deploy/" in codeowners
    assert "magnet_harvester/utils/auth.py" in codeowners


# ─────────────────────────────────────────────────────────────
# P0-10: deploy/uninstall.sh 对危险路径与斜杠重复恒拒绝
# ─────────────────────────────────────────────────────────────


@settings(max_examples=25, deadline=None)
@given(
    dangerous_prefix=st.one_of(
        st.integers(min_value=1, max_value=12).map(lambda n: "/" * n),
        st.integers(min_value=1, max_value=9).map(lambda n: f"/vol{n}/1000"),
        st.sampled_from(
            [
                "/etc",
                "/etc/nginx",
                "/usr",
                "/usr/local",
                "/bin",
                "/sbin",
                "/var",
                "/opt",
                "/root",
                "/home/alice",
                "/vol1/1000/../..",
                "/tmp/a/../../etc",
            ]
        ),
    )
)
def test_p0_10_uninstall_rejects_dangerous_prefixes_property(dangerous_prefix: str) -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("无可用 bash 环境")
    env = dict(os.environ)
    env["MSYS_NO_PATHCONV"] = "1"
    proc = subprocess.run(
        [
            bash,
            _to_bash_path(UNINSTALL_SH),
            "--prefix",
            dangerous_prefix,
            "--purge",
            "--yes",
            "--allow-any-disk",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0, (
        f"危险路径未被拒绝: {dangerous_prefix!r}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
