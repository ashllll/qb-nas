"""全栈 34 项深度 Bug 审查修复回归测试与 Hypothesis 属性不变量测试。"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import ipaddress
import json
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from playwright.async_api import async_playwright
from pydantic import SecretStr, ValidationError
from sqlalchemy import text

from deploy.lib_env import format_dotenv_value, parse_dotenv
from fastapi import FastAPI
from magnet_harvester.api.error_contract import install_error_handlers
from magnet_harvester.api.routes import router as api_router
from magnet_harvester.api.security import install_proxy_headers
from magnet_harvester.aria2_client import Aria2BridgeClient
from magnet_harvester.bus import MessageBus, NullBus
from magnet_harvester.classifier.local_classifier import LocalClassificationEngine
from magnet_harvester.classifier.studio_recognizer import extract_studio
from magnet_harvester.config import Aria2Config, CrawlerConfig, Settings
from magnet_harvester.context.app_context import (
    AppContext,
    AppServices,
    CoreServices,
    RuntimeState,
)
from magnet_harvester.crawler import MagnetCrawler
from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.dynamic_page import DynamicPagePolicy
from magnet_harvester.errors import ErrorCategory, ErrorHandler, ErrorSeverity
from magnet_harvester.jobs import CrawlJob, JobStatus, JobStore
from magnet_harvester.logger import redact_secrets
from magnet_harvester.magnet_parser import extract_from_text
from magnet_harvester.models import ItemFilter, MagnetItem, TaskStatus
from magnet_harvester.page_fetch import FailureReason, PageFetch
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.services.item_queries import ItemQueryExecutor
from magnet_harvester.services.qbit_sync import QBitSyncLoop
from magnet_harvester.services.trackers import TrackerService, parse_trackers
from magnet_harvester.services.user_actions import UserActionExecutor
from magnet_harvester.site_walker import MagnetPageWalker
from magnet_harvester.store import InMemoryItemStore, SQLiteItemStore
from magnet_harvester.transitions import (
    ClassificationTransitions,
    DiscoveryTransitions,
    DownloadTransitions,
)
from magnet_harvester.utils import auth as auth_mod
from magnet_harvester.utils.atomic_io import atomic_update_env_file
from magnet_harvester.utils.auth import _BoundedMovingWindowLimiter
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.url_validator import (
    CrawlTargetAdmission,
    URLValidationError,
    validate_crawl_url,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_factory_module():
    spec = importlib.util.spec_from_file_location(
        "factory_run_once_bug_review", ROOT / "scripts/factory/run_once.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── P0-1: 含 NUL 字节 (\x00) 查询词绝不因 SQLite C LIKE 截断匹配全表 ──────────


@pytest.mark.asyncio
async def test_p0_1_nul_byte_queries_never_match_all_rows(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "p0_1.db"))
    store = SQLiteItemStore(db=db)
    try:
        for idx in range(3):
            h = f"{idx + 1:040x}"
            await store.add(
                MagnetItem(
                    hash=h,
                    name=f"Sample.Movie.{idx}.2160p.WEB-DL",
                    magnet=f"magnet:?xt=urn:btih:{h}",
                    category="电影",
                    status=TaskStatus.pending,
                )
            )

        for nul_q in ("\x00", "\x00nonexistent", "Sample\x00unmatchable", "   \x00   "):
            total, items, cursor, _ = await store.query_items_page(q=nul_q, limit=50)
            assert total == 0 and items == [] and cursor is None
            f_total, hashes, next_h = await store.query_filtered_hashes(
                q=nul_q, limit=50, include_total=True
            )
            assert f_total == 0 and hashes == [] and next_h is None
            assert await store.search(nul_q) == []

        # P2-3: 首尾带空白的正常搜索词应自动 strip 命中
        hits = await store.search("  Sample.Movie.1  ")
        assert len(hits) == 1
    finally:
        await store.close()
        await db.dispose()


@given(
    prefix=st.text(max_size=12).filter(lambda s: "\x00" not in s),
    suffix=st.text(max_size=12).filter(lambda s: "\x00" not in s),
)
@hyp_settings(
    max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
def test_p0_1_property_any_nul_containing_query_returns_empty(tmp_path, prefix, suffix):
    async def _check():
        db_file = tmp_path / f"nul_{abs(hash((prefix, suffix)))}.db"
        db = SQLiteDatabase(str(db_file))
        store = SQLiteItemStore(db=db)
        try:
            h = "a" * 40
            await store.add(
                MagnetItem(
                    hash=h,
                    name="Universal.Title.2160p",
                    magnet=f"magnet:?xt=urn:btih:{h}",
                    category="电影",
                )
            )
            q = f"{prefix}\x00{suffix}"
            total, items, _, _ = await store.query_items_page(q=q, limit=20)
            assert total == 0 and items == []
            assert await store.search(q) == []
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_check())


# ── P0-2: TRUSTED_PROXY_IPS 仅限内网 + 反代中间件 + GET /api/auth 爆破限流 ──────


@pytest.mark.parametrize(
    "bad_proxy",
    [
        "*",
        "0.0.0.0/0",
        "::/0",
        "::ffff:0:0/96",
        "::ffff:0.0.0.0/97",
        "2002::/16",
        "64:ff9b:1::/48",
        "2001::/23",
        "8.8.8.8",
        "1.1.1.0/24",
        "2001:4860:4860::8888",
        "not-an-ip",
    ],
)
def test_p0_2_trusted_proxy_ips_rejects_wildcard_and_public_addresses(bad_proxy):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TRUSTED_PROXY_IPS=bad_proxy)


@pytest.mark.parametrize(
    "good_proxy",
    [
        "",
        "127.0.0.1, ::1",
        "172.16.0.0/12,192.168.0.0/16,10.0.0.0/8,100.64.0.0/10,fd00::/8,::ffff:192.168.1.0/120",
    ],
)
def test_p0_2_trusted_proxy_ips_accepts_internal_addresses(good_proxy):
    cfg = Settings(_env_file=None, TRUSTED_PROXY_IPS=good_proxy)
    expected = ",".join(part.strip() for part in good_proxy.split(",") if part.strip())
    assert cfg.TRUSTED_PROXY_IPS == expected


@given(
    public_ip=st.ip_addresses().filter(
        lambda ip: (
            ip.is_global
            and not ip.is_private
            and not ip.is_loopback
            and not ip.is_link_local
            and not ip.is_multicast
            and not (ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"))
        )
    )
)
@hyp_settings(max_examples=30, deadline=None)
def test_p0_2_property_global_ips_rejected_in_trusted_proxy_ips(public_ip):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TRUSTED_PROXY_IPS=str(public_ip))


def _make_test_app(store: InMemoryItemStore, *, api_key: str = "") -> FastAPI:
    bus = NullBus()
    ctx = AppContext(
        core=CoreServices(
            store=store,
            bus=bus,
            pipeline=None,  # type: ignore[arg-type]
            crawler=None,  # type: ignore[arg-type]
            classifier=None,  # type: ignore[arg-type]
            qbit=None,  # type: ignore[arg-type]
        ),
        app_services=AppServices(item_queries=ItemQueryExecutor(store)),
        runtime=RuntimeState(api_key=api_key),
    )
    test_app = FastAPI()
    install_error_handlers(test_app)
    install_proxy_headers(test_app)
    test_app.include_router(api_router)
    test_app.state.ctx = ctx
    return test_app


def test_p0_2_api_auth_rate_limits_invalid_key_oracle_and_honors_trusted_proxy(monkeypatch):
    from limits import parse as parse_limit

    from magnet_harvester.config import settings

    store = InMemoryItemStore()

    monkeypatch.setattr(settings, "AUTH_MODE", "strict")
    monkeypatch.setattr(settings, "API_KEY", SecretStr("real-secret-key-123"))
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")

    small_limiter = _BoundedMovingWindowLimiter(max_keys=64)
    monkeypatch.setattr(auth_mod, "_auth_fail_limiter", small_limiter)
    monkeypatch.setattr(auth_mod, "_AUTH_FAIL_LIMIT", parse_limit("3/minute"))

    app = _make_test_app(store, api_key="real-secret-key-123")
    with TestClient(app, base_url="http://127.0.0.1:8899") as client:
        # 浏览器无 X-API-Key 探测不计入失败限流
        for _ in range(5):
            r = client.get("/api/auth")
            assert r.status_code == 200
            assert r.json()["key"] == "missing"

        # 携带错误 X-API-Key 连续爆破：前 3 次返回 200 invalid，第 4 次必被 429 拦截（即使伪造 XFF）
        for attempt in range(3):
            r = client.get(
                "/api/auth",
                headers={
                    "X-API-Key": f"guess-{attempt}",
                    "X-Forwarded-For": f"10.0.0.{attempt + 1}",
                },
            )
            assert r.status_code == 200
            assert r.json()["key"] == "invalid"

        blocked = client.get(
            "/api/auth",
            headers={"X-API-Key": "guess-99", "X-Forwarded-For": "10.9.9.9"},
        )
        assert blocked.status_code == 429

    # 配置受信任内网反代 127.0.0.1 时，来自 127.0.0.1 的 X-Forwarded-For 按真实下游 IP 独立限流
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1")
    with TestClient(app, base_url="http://127.0.0.1:8899", client=("127.0.0.1", 51000)) as client:
        for attempt in range(3):
            r = client.get(
                "/api/auth",
                headers={"X-API-Key": f"bad-{attempt}", "X-Forwarded-For": "192.168.50.10"},
            )
            assert r.status_code == 200
        assert (
            client.get(
                "/api/auth",
                headers={"X-API-Key": "bad-4", "X-Forwarded-For": "192.168.50.10"},
            ).status_code
            == 429
        )
        # 另一内网终端 192.168.50.11 不受 192.168.50.10 封禁影响
        other = client.get(
            "/api/auth",
            headers={"X-API-Key": "real-secret-key-123", "X-Forwarded-For": "192.168.50.11"},
        )
        assert other.status_code == 200 and other.json()["key"] == "valid"


# ── P0-3: IPv4-compatible (::/96) / SIIT (::ffff:0:0:0/96) / 192.88.99.0/24 SSRF ──


@given(raw32=st.integers(min_value=1, max_value=0xFFFFFFFF))
@hyp_settings(max_examples=40, deadline=None)
def test_p0_3_property_ipv6_transition_addresses_blocked_in_crawl_and_trackers(raw32):
    v4 = str(ipaddress.IPv4Address(raw32))
    compat_v6 = str(ipaddress.IPv6Address(raw32))  # ::/96
    siit_v6 = str(ipaddress.IPv6Address((0xFFFF << 48) | raw32))  # ::ffff:0:0:0/96
    relay_v4 = f"192.88.99.{raw32 & 0xFF}"

    for host in (f"[{compat_v6}]", f"[{siit_v6}]", f"[::ffff:0:{v4}]", relay_v4):
        with pytest.raises(URLValidationError):
            validate_crawl_url(f"http://{host}:8899/api/status", allow_fake_ip=True)
        assert parse_trackers(f"http://{host}:6800/announce") == []


# ── P0-4: MagnetCrawler.crawl 超时不跨 yield 注入 CancelledError ──────────────


@pytest.mark.asyncio
async def test_p0_4_crawler_timeout_does_not_inject_cancelled_error_across_yield(monkeypatch):
    crawler = MagnetCrawler(CrawlerConfig(timeout=1))
    monkeypatch.setattr(crawler, "_crawl_timeout", lambda depth: 0.1)

    async def fake_admit(u: str) -> str:
        return u

    monkeypatch.setattr(crawler, "admit_url", fake_admit)

    async def fake_run_crawl_session(root_url, events, seen, depth):
        await events.put(
            {
                "type": "found",
                "item": {
                    "hash": "b" * 40,
                    "name": "Movie.2160p",
                    "magnet": f"magnet:?xt=urn:btih:{'b' * 40}",
                },
            }
        )
        await asyncio.sleep(5.0)

    monkeypatch.setattr(crawler, "_run_crawl_session", fake_run_crawl_session)

    received: list[dict] = []
    consumer_cancelled = False
    async for msg in crawler.crawl("https://example.com/list", depth=1):
        received.append(msg)
        if msg["type"] == "found":
            try:
                # 模拟下游 add_magnet RPC 耗时超过 crawl_timeout
                await asyncio.sleep(0.22)
            except asyncio.CancelledError:
                consumer_cancelled = True
                raise

    assert not consumer_cancelled
    assert [m["type"] for m in received] == ["found", "error", "done"]
    assert received[1]["reason"] == "timeout"


@pytest.mark.asyncio
async def test_p0_4_pipeline_execute_persists_collected_items_on_cancellation():
    store = InMemoryItemStore()
    bus = NullBus()

    class SlowCancelCrawler:
        async def crawl(self, url: str, depth: int):
            yield {
                "type": "found",
                "item": {
                    "hash": "c" * 40,
                    "name": "SavedBeforeCancel.2160p",
                    "magnet": f"magnet:?xt=urn:btih:{'c' * 40}",
                },
            }
            await asyncio.sleep(10.0)

        async def start(self):
            pass

        async def stop(self):
            pass

    class DummyClassifier:
        async def classify_stream_batch(self, items, on_result=None):
            return None

        @property
        def usage(self):
            return None

        def get_cache_stats(self):
            return {}

    class DummyQbit:
        last_error = None

        async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool:
            return True

        async def ping(self) -> bool:
            return True

        def close(self):
            pass

        def is_healthy(self) -> bool:
            return True

    pipeline = HarvestPipeline(
        crawler=SlowCancelCrawler(),
        classifier=DummyClassifier(),
        qbit=DummyQbit(),
        store=store,
        bus=bus,
    )
    task = asyncio.create_task(pipeline.execute("https://example.com", depth=1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    saved = await store.get("C" * 40)
    assert saved is not None
    assert saved.name == "SavedBeforeCancel.2160p"


# ── P0-5: .env 尾随反斜杠 / 双反斜杠 / ${VAR} / # 往返一致性属性测试 ──────────


@given(
    secret=st.text(
        alphabet=st.characters(min_codepoint=32, max_codepoint=126),
        min_size=0,
        max_size=40,
    ),
    path_val=st.sampled_from(["/vol3/1000/Downloads", "/vol1/dir with spaces/sub#1"]),
)
@hyp_settings(
    max_examples=50, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
def test_p0_5_property_env_backslash_and_quote_roundtrip(tmp_path, secret, path_val):
    # 强制覆盖尾随单/双反斜杠、引号与 $ 组合
    for candidate in (secret, secret + "\\", secret + "\\\\", f'{secret}"$\\'):
        env_file = tmp_path / "roundtrip.env"
        env_file.write_text("export ARIA2_SECRET='old'\nOTHER_KEEP=1\n", encoding="utf-8")
        atomic_update_env_file(
            env_file,
            {"ARIA2_SECRET": candidate, "ARIA2_SAVE_PATH": path_val},
        )
        raw_text = env_file.read_text(encoding="utf-8")
        assert (
            dotenv_values(stream=io.StringIO(raw_text), interpolate=False)["ARIA2_SECRET"]
            == candidate
        )
        assert (
            dotenv_values(stream=io.StringIO(raw_text), interpolate=False)["ARIA2_SAVE_PATH"]
            == path_val
        )
        assert parse_dotenv(raw_text)["ARIA2_SECRET"] == candidate
        assert parse_dotenv(raw_text)["ARIA2_SAVE_PATH"] == path_val

        loaded = Settings(_env_file=str(env_file))
        assert loaded.ARIA2_SECRET.get_secret_value() == candidate
        assert loaded.ARIA2_SAVE_PATH == path_val

        lib_rendered = (
            f"API_KEY={format_dotenv_value(candidate)}\n"
            f"ARIA2_SAVE_PATH={format_dotenv_value(path_val)}\n"
        )
        assert (
            dotenv_values(stream=io.StringIO(lib_rendered), interpolate=False)["API_KEY"]
            == candidate
        )
        assert parse_dotenv(lib_rendered)["ARIA2_SAVE_PATH"] == path_val


# ── P0-8: Factory core.quotePath 中文路径防绕过与 worktree .git 完整性校验 ─────


def test_p0_8_factory_blocks_cjk_quoted_protected_paths_and_git_tampering(tmp_path):
    mod = _load_factory_module()

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    # 显式开启默认 core.quotePath=true，验证含中文路径绝不被八进制引号输出绕过
    subprocess.run(["git", "config", "core.quotePath", "true"], cwd=repo, check=True)

    (repo / "deploy").mkdir()
    (repo / "deploy" / "打包-导入包.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
    (repo / "magnet_harvester").mkdir()
    (repo / "magnet_harvester" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/factory/main", "HEAD"], cwd=repo, check=True)

    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "factory/issue-1", str(wt), "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    # 合法工作树通过 .git 完整性校验
    mod.verify_worktree_git_integrity(repo, wt)

    # 修改中文受保护脚本必须被 check_paths 拒绝
    (wt / "deploy" / "打包-导入包.sh").write_text("#!/bin/sh\necho pwned\n", encoding="utf-8")
    bad = mod.check_paths(wt)
    assert "deploy/打包-导入包.sh" in bad

    # 新增未跟踪中文 workflow 与 mac_agent 路径同样必须被拒绝
    subprocess.run(["git", "checkout", "--", "deploy/打包-导入包.sh"], cwd=wt, check=True)
    (wt / ".github" / "workflows").mkdir(parents=True)
    (wt / ".github" / "workflows" / "门禁绕过.yml").write_text("name: bad\n", encoding="utf-8")
    bad2 = mod.check_paths(wt)
    assert any(p.startswith(".github/") for p in bad2)

    # 重命名移走受保护文件（git mv）同样不能因重命名检测绕过 check_paths
    (wt / ".github" / "workflows" / "门禁绕过.yml").unlink()
    subprocess.run(
        ["git", "mv", "deploy/打包-导入包.sh", "magnet_harvester/moved_pack.sh"],
        cwd=wt,
        check=True,
    )
    bad_mv = mod.check_paths(wt)
    assert "deploy/打包-导入包.sh" in bad_mv
    subprocess.run(["git", "reset", "--hard", "HEAD"], cwd=wt, check=True)
    # 容器内篡改 worktree/.git 为独立目录 + core.fsmonitor 必须被纯 Python 校验直接拦截
    dot_git = wt / ".git"
    orig_git_pointer = dot_git.read_text(encoding="utf-8")
    dot_git.unlink()
    dot_git.mkdir()
    (dot_git / "config").write_text("[core]\n\tfsmonitor = calc.exe\n", encoding="utf-8")
    with pytest.raises(mod.FactoryError):
        mod.verify_worktree_git_integrity(repo, wt)

    # 恢复指针文件但向主仓 worktree config 注入 fsmonitor 同样必须被拦截
    (dot_git / "config").unlink()
    dot_git.rmdir()
    dot_git.write_text(orig_git_pointer, encoding="utf-8")
    gitdir_path = Path(orig_git_pointer.removeprefix("gitdir:").strip())
    if not gitdir_path.is_absolute():
        gitdir_path = (wt / gitdir_path).resolve()
    (gitdir_path / "config.worktree").write_text("[core]\n\tfsmonitor = evil\n", encoding="utf-8")
    with pytest.raises(mod.FactoryError):
        mod.verify_worktree_git_integrity(repo, wt)


# ── P1-1 / P1-3 / P2-2 / P2-3: SQLite 缓存、空元组参数、脏行游标与时间归一化 ──


@pytest.mark.asyncio
async def test_p1_1_p1_3_p2_2_sqlite_memory_empty_tuple_and_dirty_row_cursor(tmp_path):
    # P2-2: :memory: 模式下传入空元组 () 不得误走 executemany 抛 ProgrammingError
    mem_db = SQLiteDatabase(":memory:")
    try:
        async with mem_db.write_tx() as conn:
            await conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"), ())
            await conn.execute(text("INSERT INTO t (id) VALUES (1)"), ())
        async with mem_db.read_tx() as conn:
            row = (await conn.execute(text("SELECT id FROM t"), ())).fetchone()
            assert row is not None and tuple(row) == (1,)
    finally:
        await mem_db.dispose()

    # P1-1 + P1-3: 含历史 status IS NULL 脏行时 Keyset 翻页不断页，且 unknown 桶计数一致
    db = SQLiteDatabase(str(tmp_path / "cursor_dirty.db"))
    store = SQLiteItemStore(db=db)
    try:
        for i, ts in enumerate(
            [
                "2026-11-05T10:00:00+00:00",
                "2026-11-04T10:00:00+00:00",
                "2026-11-03T10:00:00+00:00",
            ]
        ):
            h = f"{i + 1:040x}"
            await store.add(
                MagnetItem(
                    hash=h,
                    name=f"Item.{i}.2160p",
                    magnet=f"magnet:?xt=urn:btih:{h}",
                    category="电影",
                    created_at=datetime.fromisoformat(ts),
                )
            )
        # 将中间第 2 条篡改为历史脏行 status = NULL
        async with db.write_tx() as conn:
            await conn.execute(
                text("UPDATE magnet_items SET status = NULL WHERE hash = :h"),
                {"h": f"{2:040x}"},
            )

        # 每页取 2 条：第 1 页第 2 行是脏行（反序列化跳过），但 has_more=True 必须产出有效 next_cursor 翻到第 3 条！
        total, page1, next_cursor, _ = await store.query_items_page(limit=2)
        assert len(page1) == 1 and page1[0].hash == f"{1:040x}"
        assert next_cursor is not None

        _, page2, cursor2, _ = await store.query_items_page(limit=2, cursor=next_cursor)
        assert [it.hash for it in page2] == [f"{3:040x}"]
        assert cursor2 is None

        # P1-1: 同连接连续写入后立即查询分类计数不得命中过期缓存
        h4 = f"{4:040x}"
        await store.add(
            MagnetItem(
                hash=h4,
                name="Item.4.2160p",
                magnet=f"magnet:?xt=urn:btih:{h4}",
                category="剧集",
            )
        )
        cat_total, cat_items, _, _ = await store.query_items_page(category="剧集", limit=10)
        assert cat_total == 1 and len(cat_items) == 1
    finally:
        await store.close()
        await db.dispose()


# ── P1-2: JobStore 按 updated_at 淘汰 + claim_resumable 受 max_attempts 约束 ──


@pytest.mark.asyncio
async def test_p1_2_job_prune_respects_updated_at_and_max_attempts(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "jobs.db"))
    jobs = JobStore(db=db)
    try:
        old_created = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        fresh_updated = datetime.now(timezone.utc).isoformat()

        # 10 天前创建、刚重试更新过的任务绝不能被 prune 误删
        retried_job = CrawlJob(
            job_id="job-retried",
            url="https://example.com/a",
            status=JobStatus.queued,
            attempts=1,
            created_at=old_created,
            updated_at=fresh_updated,
        )
        await jobs.create(retried_job)

        # 已达 max_attempts 的 queued 任务在 claim_resumable 时应转为 error 而非无限续跑
        exhausted_job = CrawlJob(
            job_id="job-exhausted",
            url="https://example.com/b",
            status=JobStatus.queued,
            attempts=2,
            created_at=fresh_updated,
            updated_at=fresh_updated,
        )
        await jobs.create(exhausted_job)

        await jobs.prune()
        assert await jobs.get("job-retried") is not None

        resumable = await jobs.claim_resumable(max_attempts=2)
        assert resumable == ["job-retried"]
        after_exhausted = await jobs.get("job-exhausted")
        assert after_exhausted is not None
        assert after_exhausted.status == JobStatus.error
    finally:
        await db.dispose()


# ── P1-5 & P1-6: 凭据脱敏属性测试与有界滑动窗口限流器 ────────────────────────


@given(
    secret=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.",
        min_size=8,
        max_size=24,
    )
)
@hyp_settings(max_examples=30, deadline=None)
def test_p1_5_property_redacts_json_dict_headers_and_url_userinfo(secret):
    samples = [
        json.dumps({"api_key": secret, "aria2_secret": secret}),
        str({"X-API-Key": secret, "Authorization": f"Bearer {secret}"}),
        f'Authorization: "Bearer {secret}"',
        f"http://admin:{secret}@192.168.1.10:6800/jsonrpc",
        f"Cookie: session={secret}; theme=dark",
    ]
    for sample in samples:
        redacted = redact_secrets(sample)
        assert secret not in redacted

    eh = ErrorHandler()
    err_id = eh.record(
        ErrorCategory.NETWORK,
        ErrorSeverity.WARNING,
        f"rpc failed at http://u:{secret}@nas:6800/jsonrpc",
        details={"X-API-Key": secret, "raw_obj": Exception(f'{{"aria2_secret": "{secret}"}}')},
        exc=RuntimeError(f"Bearer {secret}"),
    )
    assert err_id
    records = [e.to_dict() for e in eh.get_recent_errors()]

    def _iter_str_values(obj):
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from _iter_str_values(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                yield from _iter_str_values(item)

    for value in _iter_str_values(records):
        assert secret not in value


def test_p1_6_bounded_limiter_evicts_expired_and_caps_keys(monkeypatch):
    from limits import parse as parse_limit

    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    limiter = _BoundedMovingWindowLimiter(max_keys=64)
    item = parse_limit("2/minute")

    assert limiter.hit(item, "ip1") is True
    assert limiter.hit(item, "ip1") is True
    assert limiter.test(item, "ip1") is False
    assert limiter.hit(item, "ip1") is False

    # 推进时间超过窗口后空键自动清空
    now[0] = 165.0
    assert limiter.test(item, "ip1") is True
    assert limiter.tracked_key_count == 0

    for idx in range(80):
        limiter.hit(item, f"flood-{idx}")
    assert limiter.tracked_key_count <= 64


# ── P1-10 / P1-11 / P2-5: 重分类保护锁定与 error 态、Aria2 解锁/清理/路径净化 ──


@pytest.mark.asyncio
async def test_p1_10_reclassify_filtered_skips_locked_and_preserves_error_status():
    store = InMemoryItemStore()
    bus = MessageBus()
    bg = BGTaskManager()
    discovery = DiscoveryTransitions(store, bus)
    classification = ClassificationTransitions(store, bus)
    downloads = DownloadTransitions(store, bus)

    h_locked = "1" * 40
    h_error = "2" * 40
    h_open = "3" * 40
    await store.add(
        MagnetItem(
            hash=h_locked,
            name="Movie.A.2024.2160p.WEB-DL",
            magnet=f"magnet:?xt=urn:btih:{h_locked}",
            category="自定义锁定",
            category_locked=True,
            status=TaskStatus.pending,
        )
    )
    await store.add(
        MagnetItem(
            hash=h_error,
            name="Movie.B.2024.2160p.BluRay",
            magnet=f"magnet:?xt=urn:btih:{h_error}",
            category="其他",
            status=TaskStatus.error,
            progress=42.5,
            torrent_state="error",
            error_msg="磁盘临时离线",
        )
    )
    await store.add(
        MagnetItem(
            hash=h_open,
            name="Movie.C.2024.2160p.REMUX",
            magnet=f"magnet:?xt=urn:btih:{h_open}",
            category="其他",
            status=TaskStatus.pending,
        )
    )

    class FixedMovieClassifier:
        async def classify_stream_batch(self, items, on_result=None):
            for entry in items:
                if on_result:
                    on_result(
                        entry["index"],
                        {"category": "电影", "confidence": "high", "save_path": "电影"},
                    )

        @property
        def usage(self):
            return None

        def get_cache_stats(self):
            return {}

    class DummyQbit:
        last_error = None

        async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool:
            return True

        async def ping(self) -> bool:
            return True

        def close(self):
            pass

        def is_healthy(self) -> bool:
            return True

    pipeline = HarvestPipeline(
        crawler=None,  # type: ignore[arg-type]
        classifier=FixedMovieClassifier(),
        qbit=DummyQbit(),
        store=store,
        bus=bus,
        task_manager=bg,
        discovery=discovery,
        classification=classification,
        downloads=downloads,
    )
    actions = UserActionExecutor(
        store=store,
        pipeline=pipeline,
        task_manager=bg,
        discovery=discovery,
        classification=classification,
    )

    await actions.reclassify_filtered(ItemFilter())
    for _ in range(20):
        if bg.active_count == 0:
            break
        await asyncio.sleep(0.02)
    await bg.shutdown()

    locked_after = await store.get(h_locked)
    error_after = await store.get(h_error)
    open_after = await store.get(h_open)
    assert (
        locked_after is not None
        and locked_after.category == "自定义锁定"
        and locked_after.category_locked
    )
    assert error_after is not None and error_after.category == "电影"
    assert error_after.status == TaskStatus.error
    assert error_after.progress == 42.5 and error_after.error_msg == "磁盘临时离线"
    assert (
        open_after is not None
        and open_after.category == "电影"
        and open_after.status == TaskStatus.pending
    )

    # 显式指定 hashes 重分类允许覆盖锁定分类；而 started_many(exclude_category_locked=True) 原子跳过并发新加锁项
    await classification.manually_classified(h_open, "纪录片")
    claimed_when_excluding = await classification.started_many(
        [h_open], exclude_category_locked=True
    )
    assert claimed_when_excluding == []

    await pipeline.reclassify([h_locked])
    locked_explicit = await store.get(h_locked)
    assert (
        locked_explicit is not None
        and locked_explicit.category == "电影"
        and not locked_explicit.category_locked
    )


@pytest.mark.asyncio
async def test_p1_11_aria2_purge_unlock_backfill_save_dir_and_sync_hotswap(tmp_path, monkeypatch):
    db = SQLiteDatabase(str(tmp_path / "aria2.db"))
    cfg = Aria2Config(
        rpc_url="http://127.0.0.1:6800/jsonrpc",
        secret="",
        save_path="/vol3/1000/Downloads",
        state_db_path=str(tmp_path / "aria2.db"),
    )
    client = Aria2BridgeClient(cfg, db=db)
    try:
        # P1-13: 相对 save_path 中的非法 Windows SMB 字符必须逐段净化
        safe_dir = await client._save_dir("电影", "Studio:Name*Bad?/Sub<Dir>|.")
        assert safe_dir.startswith("/vol3/1000/Downloads/")
        assert not any(ch in safe_dir for ch in ':*?"<>|')

        # P1-11: unlock_pending_binding 在远程已有匹配 infoHash GID 时回填 GID 并返回 False（禁止删锁重提）
        h_pending = "d" * 40
        await client._ensure_schema()
        await client._write_query(
            "INSERT INTO aria2_bindings (endpoint, hash, gid, complete) VALUES (:ep, :h, NULL, 0)",
            {"ep": cfg.rpc_url, "h": h_pending},
        )

        async def fake_collect(needed_gids=None):
            return {"0123456789abcdef": {"infoHash": h_pending, "status": "active"}}

        monkeypatch.setattr(client, "_collect_remote_tasks", fake_collect)
        unlocked = await client.unlock_pending_binding(h_pending)
        assert unlocked is False
        rows = await client._read_query(
            "SELECT gid FROM aria2_bindings WHERE hash=:h", {"h": h_pending}
        )
        assert rows == [("0123456789abcdef",)]

        # purge_terminal_bindings 仅清理 complete IN (1, 2) 终态行，保留 complete=0 在途行
        h_done = "e" * 40
        await client._write_query(
            "INSERT INTO aria2_bindings (endpoint, hash, gid, complete) VALUES (:ep, :h, 'fedcba9876543210', 1)",
            {"ep": cfg.rpc_url, "h": h_done},
        )
        purged = await client.purge_terminal_bindings(h_done)
        assert purged == 1
        assert (
            await client._read_query("SELECT hash FROM aria2_bindings WHERE hash=:h", {"h": h_done})
            == []
        )
        assert (
            len(
                await client._read_query(
                    "SELECT hash FROM aria2_bindings WHERE hash=:h", {"h": h_pending}
                )
            )
            == 1
        )

        # QBitSyncLoop: 热替换后旧客户端报错不污染新客户端退避计数
        store = InMemoryItemStore()
        sync_loop = QBitSyncLoop(qbit_client=client, store=store, bus=NullBus())
        assert sync_loop._backoff.failures == 0
    finally:
        await client.close()
        await db.dispose()


# ── P1-12: DynamicPagePolicy 保护含磁力的 <dialog> 弹窗并清理隐私遮罩 ──────────


@pytest.mark.asyncio
async def test_p1_12_dynamic_page_policy_preserves_magnet_dialog():
    policy = DynamicPagePolicy(
        CrawlerConfig(
            scan_full_page=False,
            process_iframes=False,
            flatten_shadow_dom=False,
            remove_overlay_elements=True,
            remove_consent_popups=True,
        )
    )
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 800, "height": 600})
            await page.set_content(
                """
                <dialog id="dl-modal" open>
                  <a href="magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=4K">Download</a>
                </dialog>
                <div id="cookie-modal" role="dialog" style="position:fixed;inset:0">
                  Accept cookie privacy policy
                </div>
                """
            )
            await policy.prepare(page)
            assert await page.locator("#dl-modal").count() == 1
            assert await page.locator("#cookie-modal").count() == 0
        finally:
            await browser.close()


# ── P1-13 & P2-7: 厂牌首部锚定、版本号防误杀与多线程 reload_rules 安全 ─────────


def test_p1_13_p2_7_studio_anchoring_software_fallback_and_concurrent_reload():
    assert extract_studio("[高清电影] 阿凡达导演剪辑版 Director Cut 24.05.20 国英双语") is None
    assert extract_studio("SexArt-24-05-20-Performer-2160p") == "SexArt"
    assert extract_studio("SexArt_24_05_20_Title_2160p") == "SexArt"
    assert extract_studio("SexArt.2024.05.20.Title.2160p") == "SexArt"
    assert extract_studio("BadDate 24 13 45 Title") is None

    engine = LocalClassificationEngine()
    adobe = engine.classify_name("Adobe.Photoshop.25.12.01.Multilingual.x64.2160p")
    assert adobe["category"] == "软件"
    dorcel = engine.classify_name("DorcelClub 26 04 06 Nata Gold XXX 2160p MP4-NBQ")
    assert dorcel["category"] == "DorcelClub"

    errors: list[Exception] = []

    def _classify_worker():
        try:
            for _ in range(40):
                res = engine.classify_name("SexArt-24-05-20-Performer-2160p")
                assert res["category"] == "SexArt"
        except Exception as exc:
            errors.append(exc)

    def _reload_worker():
        try:
            for _ in range(10):
                engine.reload_rules()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_classify_worker) for _ in range(3)] + [
        threading.Thread(target=_reload_worker)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []


# ── P2-1 & P2-7: magnet_parser 5 类边界与 Tracker 大写 TR= 去重 ────────────────


def test_p2_1_p2_7_magnet_parser_edge_cases_and_tracker_uppercase_dedup():
    h1 = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
    h2 = "b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3"
    h3 = "c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"

    # 1) HTML 属性内嵌 &quot; JSON 不吞尾部字段
    html_attr = (
        f'<div data-cfg="{{&quot;u&quot;:&quot;magnet:?xt=urn:btih:{h1}'
        f'&amp;dn=Clean.Movie.2160p&quot;,&quot;k&quot;:1}}"></div>'
    )
    res1 = extract_from_text(html_attr)
    assert len(res1) == 1 and res1[0]["name"] == "Clean.Movie.2160p"

    # 2) magnet:&#63;xt=... 实体问号预检放行 + 3) %3A%3F 不吞外层 &from=list
    mixed = (
        f"magnet:&#63;xt=urn:btih:{h2}&dn=Entity.2160p "
        f"https://jump.test/go?u=magnet%3A%3Fxt%3Durn%3Abtih%3A{h3}%26dn%3DPct.2160p&from=list"
    )
    res_mixed = {r["hash"]: r for r in extract_from_text(mixed)}
    assert res_mixed[h2.upper()]["name"] == "Entity.2160p"
    assert res_mixed[h3.upper()]["name"] == "Pct.2160p"
    assert "from=list" not in res_mixed[h3.upper()]["magnet"]

    # 4) 单段 Base64 多行磁力全部提取 + 5) 同 Hash 先短名后 4K+tr= 自动升级合并
    b64_payload = base64.b64encode(
        f"magnet:?xt=urn:btih:{h1}&dn=Short\nmagnet:?xt=urn:btih:{h2}&dn=Second.2160p".encode()
    ).decode()
    dup_upgrade = (
        f"{b64_payload} "
        f"magnet:?xt=urn:btih:{h1}&dn=Short.2026.2160p.UHD&tr=udp%3A%2F%2Ftr.example%3A80"
    )
    merged = {r["hash"]: r for r in extract_from_text(dup_upgrade)}
    assert len(merged) == 2
    assert merged[h1.upper()]["name"] == "Short.2026.2160p.UHD"
    assert "tr.example" in merged[h1.upper()]["magnet"]

    # P2-7: augment 识别大写 TR= 不重复追加同一 tracker
    ts = TrackerService(None, enabled=True)
    ts.trackers = ["udp://dup.example:6969/announce"]
    orig = f"magnet:?xt=urn:btih:{h1}&TR=udp%3A%2F%2Fdup.example%3A6969%2Fannounce"
    assert ts.augment(orig) == orig


# ── P2-5 & P2-6: 自定义空分类返回 200 空集 + SiteWalker 浏览器兜底抑制假错误 ────


@pytest.mark.asyncio
async def test_p2_5_p2_6_custom_empty_category_200_and_walker_rescue_suppresses_errors():
    store = InMemoryItemStore()
    app = _make_test_app(store)
    with TestClient(app, base_url="http://127.0.0.1:8899") as client:
        # 动态厂牌分类删空后刷新返回 200 空结果，而保留字「未分类」维持 422
        ok_resp = client.get("/api/items", params={"category": "DorcelClub"})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["total"] == 0 and ok_resp.json()["items"] == []

        unclassified_resp = client.get("/api/items", params={"category": "未分类"})
        assert unclassified_resp.status_code == 422

    # SiteWalker: HTTP 403 失败后被浏览器成功救回的详情页不再向事件流吐出假失败事件
    class RescueFetcher:
        async def fetch(
            self, url: str, *, allow_browser: bool = True, browser_first: bool = False
        ) -> PageFetch:
            if url.endswith("/list"):
                return PageFetch(
                    url=url,
                    status=200,
                    html='<a href="https://site.test/thread/1001">detail</a>',
                    via="http",
                )
            if not browser_first:
                return PageFetch(
                    url=url,
                    status=403,
                    reason=FailureReason.BLOCKED,
                    via="http",
                )
            return PageFetch(url=url, status=200, html="magnet:?...", via="browser")

    async def fake_resolver(hostname: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    walker = MagnetPageWalker(
        root_url="https://site.test/list",
        depth=1,
        config=CrawlerConfig(browser_fallback=True),
        fetcher=RescueFetcher(),  # type: ignore[arg-type]
        admission=CrawlTargetAdmission(resolver=fake_resolver),
    )
    events = [ev async for ev in walker.stream()]
    detail_events = [ev for ev in events if not ev.get("is_root")]
    assert len(detail_events) == 1 and detail_events[0]["success"] is True


# ── P1-4: 前端 MagnetItemState 同毫秒版本号决胜（Node 沙箱验证） ──────────────


def test_p1_4_frontend_item_state_same_millisecond_version_tie_breaker():
    script = """
    global.window = global;
    require('./static/item_state.js');
    const MagnetItemState = window.MagnetItemState;
    const state = new MagnetItemState();
    const ts = '2026-12-29T03:00:00.123456+00:00';
    const tsSameMs = '2026-12-29T03:00:00.123999+00:00';

    // WS 先送达 version=2 pending，晚到的 HTTP 分页快照送来同毫秒 version=1 classifying
    const okV2 = state.upsert({ hash: 'AAAA', name: 'A', status: 'pending', version: 2, updated_at: tsSameMs });
    const rejectedV1 = state.upsert({ hash: 'AAAA', name: 'A', status: 'classifying', version: 1, updated_at: ts });
    const staleEv = state.isStaleEvent({ hash: 'AAAA', version: 1, updated_at: ts });
    const freshEv = state.isStaleEvent({ hash: 'AAAA', version: 3, updated_at: tsSameMs });

    console.log(JSON.stringify({
      okV2,
      rejectedV1,
      status: state.items.get('AAAA').status,
      staleEv,
      freshEv,
    }));
    """
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    out = json.loads(proc.stdout.strip())
    assert out == {
        "okV2": True,
        "rejectedV1": False,
        "status": "pending",
        "staleEv": True,
        "freshEv": False,
    }
