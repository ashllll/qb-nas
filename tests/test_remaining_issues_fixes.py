"""第二轮全栈深度复查缺陷（3 P0 / 18 P1 / 18 P2 + P3）回归测试与 Hypothesis 属性测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from dotenv import dotenv_values
from hypothesis import given, settings as hyp_settings, strategies as st
from playwright.async_api import async_playwright
from sqlalchemy import text

from magnet_harvester.aria2_client import (
    Aria2AuthError,
    Aria2BridgeClient,
    Aria2RPCError,
    _extract_unique_btih,
)
from magnet_harvester.bus import Event, EventType, MessageBus, NullBus
from magnet_harvester.classifier.local_classifier import LocalClassificationEngine
from magnet_harvester.config import Aria2Config, CrawlerConfig
from magnet_harvester.context.app_context import QBitReplacementTarget, QBitRuntime
from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.errors import ErrorCategory, ErrorHandler, ErrorSeverity
from magnet_harvester.jobs import CrawlJob, JobStatus, JobStore
from magnet_harvester.logger import redact_secrets
from magnet_harvester.magnet_parser import extract_from_text, parse_magnet
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.page_fetch import (
    _DISABLE_SERVICE_WORKER_SCRIPT,
    FailureReason,
    PageFetch,
    PageFetcher,
    _safe_decode,
)
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.services.ingest import IngestService
from magnet_harvester.services.qbit_sync import QBitSyncLoop
from magnet_harvester.services.trackers import parse_trackers
from magnet_harvester.site_walker import MagnetPageWalker
from magnet_harvester.store import InMemoryItemStore, SQLiteItemStore
from magnet_harvester.transitions import ClassificationTransitions, DownloadTransitions
from magnet_harvester.utils.atomic_io import atomic_update_env_file
from magnet_harvester.utils.torrent import torrent_to_magnet
from magnet_harvester.utils.url_validator import (
    CrawlTargetAdmission,
    URLValidationError,
    validate_crawl_url,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bencode(obj: object) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode("ascii")
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode("ascii") + obj
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(item) for item in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(obj.items(), key=lambda kv: kv[0])
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


# ── P0-1: Playwright 浏览器双重 SSRF 防护（window.open + SharedWorker + context.route）──


@pytest.mark.asyncio
async def test_p0_playwright_blocks_shared_worker_and_window_open_ssrf():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context()
            await context.add_init_script(_DISABLE_SERVICE_WORKER_SCRIPT)
            page = await context.new_page()
            fetcher = PageFetcher(CrawlerConfig())
            await fetcher._guard_context_setup(context, page, {})

            await page.set_content("<html><body>ok</body></html>")
            result = await page.evaluate(
                """() => {
                    let swErr = "";
                    try {
                        new SharedWorker(URL.createObjectURL(new Blob(
                            ["fetch('http://127.0.0.1:8899/api/status')"],
                            { type: "application/javascript" }
                        )));
                    } catch (e) {
                        swErr = String(e);
                    }
                    const popup = window.open("http://127.0.0.1:8899/api/status");
                    return {
                        sharedWorkerType: typeof SharedWorker,
                        serviceWorkerType: typeof navigator.serviceWorker,
                        swErr,
                        popupIsNull: popup === null,
                    };
                }"""
            )
            assert result["sharedWorkerType"] == "undefined"
            assert result["serviceWorkerType"] == "undefined"
            assert result["swErr"]
            assert result["popupIsNull"] is True
        finally:
            await browser.close()


# ── P0-2 & P0-3: Factory .git 配置单行/危险键拦截与 check_paths 强化 ───────────


def test_p0_factory_blocks_inline_section_gpg_worktree_config_and_symlink_paths(tmp_path):
    mod = _load_module("factory_run_once_r2", "scripts/factory/run_once.py")

    # 1) 单行节头 + 危险键 + [gpg]/[commit] 全部拦截
    for idx, content in enumerate(
        (
            "[core] sshCommand = id\n",
            '[core "a]b"] hooksPath = /tmp/evil\n',
            "[commit]\n\tgpgsign = true\n",
            "[gpg]\n\tprogram = /tmp/evil.sh\n",
            "[core]\n\talternateRefsCommand = id\n",
            "[uploadpack]\n\tpackObjectsHook = id\n",
            '[difftool "x"]\n\tcmd = id\n',
        )
    ):
        cfg = tmp_path / f"cfg_{idx}"
        cfg.write_text(content, encoding="utf-8")
        with pytest.raises(mod.FactoryError):
            mod._inspect_git_config_file(cfg)

    # worktree config 仅允许白名单无害键
    wt_cfg = tmp_path / "config.worktree"
    wt_cfg.write_text("[core]\n\tfilemode = false\n\tautocrlf = false\n", encoding="utf-8")
    mod._inspect_git_config_file(wt_cfg, strict_allowlist=True)
    wt_cfg.write_text("[core]\n\tcustomUnknown = 1\n", encoding="utf-8")
    with pytest.raises(mod.FactoryError):
        mod._inspect_git_config_file(wt_cfg, strict_allowlist=True)

    # 2) 大小写变体、子目录 .gitattributes/.env、120000 symlink 全拦截
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "magnet_harvester").mkdir()
    (repo / "magnet_harvester" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/factory/main", "HEAD"], cwd=repo, check=True)

    # 子目录 .gitattributes 与 .env
    (repo / "magnet_harvester" / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
    (repo / "magnet_harvester" / ".env").write_text("API_KEY=x\n", encoding="utf-8")
    bad = mod.check_paths(repo)
    assert "magnet_harvester/.gitattributes" in bad
    assert "magnet_harvester/.env" in bad
    (repo / "magnet_harvester" / ".gitattributes").unlink()
    (repo / "magnet_harvester" / ".env").unlink()

    # 暂存 120000 symlink 对象必须拦截
    blob_hash = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        input="../scripts/preflight.sh",
        text=True,
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout.strip()
    subprocess.run(
        [
            "git",
            "update-index",
            "--add",
            "--cacheinfo",
            f"120000,{blob_hash},magnet_harvester/link.py",
        ],
        cwd=repo,
        check=True,
    )
    bad_link = mod.check_paths(repo)
    assert any("link.py" in entry for entry in bad_link)


# ── P1-1 & P1-2: ClassificationTransitions 持久化原子恢复（防崩溃丢失/TOCTOU）───


@pytest.mark.asyncio
async def test_p1_classification_transitions_persist_error_state_across_failure_and_restart(
    tmp_path,
):
    db_path = str(tmp_path / "classifying_persist.db")
    db = SQLiteDatabase(db_path)
    store = SQLiteItemStore(db=db)
    bus = NullBus()
    classification = ClassificationTransitions(store, bus)

    h_err_fail = "1" * 40
    h_err_crash = "2" * 40
    h_pending_crash = "3" * 40
    try:
        await store.add(
            MagnetItem(
                hash=h_err_fail,
                name="ErrFail.2160p",
                magnet=f"magnet:?xt=urn:btih:{h_err_fail}",
                status=TaskStatus.error,
                progress=42.5,
                torrent_state="removed",
                error_msg="任务已从下载器移除",
            )
        )
        await store.add(
            MagnetItem(
                hash=h_err_crash,
                name="ErrCrash.2160p",
                magnet=f"magnet:?xt=urn:btih:{h_err_crash}",
                status=TaskStatus.error,
                progress=77.0,
                torrent_state="disk_full",
                error_msg="磁盘空间不足",
            )
        )
        await store.add(
            MagnetItem(
                hash=h_pending_crash,
                name="PendingCrash.2160p",
                magnet=f"magnet:?xt=urn:btih:{h_pending_crash}",
                status=TaskStatus.pending,
            )
        )

        # 单条 failed() 恢复原 error 状态与进度/错误详情
        assert await classification.started(h_err_fail) is True
        await classification.failed(h_err_fail, "提交前分类失败")
        restored = await store.get(h_err_fail)
        assert restored is not None
        assert restored.status == TaskStatus.error
        assert restored.progress == 42.5
        assert restored.torrent_state == "removed"
        assert restored.error_msg == "任务已从下载器移除"

        # 进入 classifying 后模拟进程崩溃重启（新建 store/transitions 实例）
        claimed = await classification.started_many([h_err_crash, h_pending_crash])
        assert len(claimed) == 2
        assert "classifying_from_error" not in claimed[0].model_dump()
    finally:
        await db.dispose()

    db2 = SQLiteDatabase(db_path)
    store2 = SQLiteItemStore(db=db2)
    downloads2 = DownloadTransitions(store2, NullBus())
    try:
        recovered = await downloads2.recover_interrupted()
        assert recovered == 2
        err_after = await store2.get(h_err_crash)
        pend_after = await store2.get(h_pending_crash)
        assert err_after is not None and err_after.status == TaskStatus.error
        assert err_after.progress == 77.0 and err_after.torrent_state == "disk_full"
        assert err_after.error_msg == "磁盘空间不足"
        assert pend_after is not None and pend_after.status == TaskStatus.pending
        assert pend_after.error_msg is None
    finally:
        await db2.dispose()


# ── P1-3: HarvestPipeline._stream_classify() 取消回滚保护（含 missing_hashes）───


@pytest.mark.asyncio
async def test_p1_stream_classify_rolls_back_on_start_emit_and_classified_many_cancel():
    store = InMemoryItemStore()
    h1, h2 = "a" * 40, "b" * 40
    await store.add(MagnetItem(hash=h1, name="A.2160p", magnet=f"magnet:?xt=urn:btih:{h1}"))
    await store.add(MagnetItem(hash=h2, name="B.2160p", magnet=f"magnet:?xt=urn:btih:{h2}"))

    class CancelOnStartBus(MessageBus):
        async def emit(self, event: Event) -> None:
            if event.type == EventType.CLASSIFY_START:
                raise asyncio.CancelledError()
            await super().emit(event)

    class DummyClassifier:
        async def classify_stream_batch(self, items, on_result=None):
            if on_result and items:
                on_result(0, {"category": "电影", "confidence": "high", "save_path": "电影"})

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

    # 窗口 A：CLASSIFY_START 发射阶段取消，必须全部回滚出 classifying
    bus_a = CancelOnStartBus()
    pipe_a = HarvestPipeline(
        crawler=None,  # type: ignore[arg-type]
        classifier=DummyClassifier(),
        qbit=DummyQbit(),
        store=store,
        bus=bus_a,
    )
    items = [await store.get(h1), await store.get(h2)]
    with pytest.raises(asyncio.CancelledError):
        await pipe_a._stream_classify([i for i in items if i is not None])
    assert (await store.get(h1)).status == TaskStatus.pending
    assert (await store.get(h2)).status == TaskStatus.pending

    # 窗口 B：classified_many 取消时，h1（pairs）与 h2（missing_hashes）均必须回滚
    pipe_b = HarvestPipeline(
        crawler=None,  # type: ignore[arg-type]
        classifier=DummyClassifier(),
        qbit=DummyQbit(),
        store=store,
        bus=NullBus(),
    )

    async def cancel_classified_many(pairs):
        raise asyncio.CancelledError()

    pipe_b._classification.classified_many = cancel_classified_many  # type: ignore[method-assign]
    items_b = [await store.get(h1), await store.get(h2)]
    with pytest.raises(asyncio.CancelledError):
        await pipe_b._stream_classify([i for i in items_b if i is not None])
    assert (await store.get(h1)).status == TaskStatus.pending
    assert (await store.get(h2)).status == TaskStatus.pending


# ── P1-4: QBitSyncLoop 热替换代际隔离（旧端点结果不污染新端点与 DB）──────────


@pytest.mark.asyncio
async def test_p1_qbit_sync_hotswap_discards_stale_in_flight_round():
    store = InMemoryItemStore()
    h1 = "c" * 40
    await store.add(
        MagnetItem(
            hash=h1,
            name="Downloading.2160p",
            magnet=f"magnet:?xt=urn:btih:{h1}",
            status=TaskStatus.downloading,
            progress=50.0,
        )
    )
    poll_started = asyncio.Event()
    release_poll = asyncio.Event()

    class OldClient:
        async def poll_torrent_snapshot_with_removed(self, active_hashes=None):
            poll_started.set()
            await release_poll.wait()
            return {}, {h1}

    class NewClient:
        async def poll_torrent_snapshot_with_removed(self, active_hashes=None):
            return {}, set()

    old_c = OldClient()
    new_c = NewClient()
    loop = QBitSyncLoop(qbit_client=old_c, store=store, bus=NullBus())  # type: ignore[arg-type]
    gen = loop._client_gen

    task = asyncio.create_task(loop._sync_round(old_c, store, gen))  # type: ignore[arg-type]
    await poll_started.wait()
    await loop.replace_qbit_client(new_c)  # type: ignore[arg-type]
    release_poll.set()
    await task

    item = await store.get(h1)
    assert item is not None
    assert item.status == TaskStatus.downloading
    assert loop._removed_pending == set()


# ── P1-5: IDNA 全角点号/数字 SSRF 防护属性测试 ────────────────────────────────


@given(
    dot=st.sampled_from(["。", "．", "｡"]),
    oct3=st.integers(min_value=0, max_value=255),
    oct4=st.integers(min_value=1, max_value=254),
)
@hyp_settings(max_examples=25, deadline=None)
def test_p1_property_idna_fullwidth_dots_blocked_in_validator_and_trackers(dot, oct3, oct4):
    loopback_host = f"127{dot}0{dot}0{dot}1"
    meta_host = f"169{dot}254{dot}169{dot}254"
    fake_host = f"198{dot}18{dot}{oct3}{dot}{oct4}"
    for host in (loopback_host, meta_host, f"localhost{dot}", "１２７。０。０。１"):
        with pytest.raises(URLValidationError):
            validate_crawl_url(f"http://{host}:8899/api/status", allow_fake_ip=True)
        assert parse_trackers(f"http://{host}:6800/announce") == []
    with pytest.raises(URLValidationError):
        validate_crawl_url(f"http://{fake_host}/", allow_fake_ip=True)


# ── P1-6 / P1-7 / P2-5: magnet_parser 引号实体、+ 解码与 %3A btih 互通 ─────────


def test_p1_p2_magnet_parser_apostrophe_plus_and_percent_encoded_xt_aria2_parity():
    h = "0123456789abcdef0123456789abcdef01234567"

    # &apos; 在 dn 中且位于 xt 之前，不再被误截断
    html_apos = f'<a href="magnet:?dn=Ocean&apos;s.Eleven.2001.2160p&amp;xt=urn:btih:{h}">DL</a>'
    res_apos = extract_from_text(html_apos)
    assert len(res_apos) == 1
    assert res_apos[0]["hash"] == h.upper()
    assert res_apos[0]["name"] == "Ocean's.Eleven.2001.2160p"

    # JSON 转义引号 \" 不截断标题与 tr=
    json_str = (
        f'{{"url":"magnet:?xt=urn:btih:{h}\\u0026dn=The \\"Best\\" Movie 2160p'
        '\\u0026tr=udp://t.example:80"}}'
    )
    res_json = extract_from_text(json_str)
    assert len(res_json) == 1
    assert res_json[0]["name"] == 'The "Best" Movie 2160p'
    assert "t.example:80" in res_json[0]["magnet"]

    # dn= 解码 + 为空格，但 tr= 保持原样不破坏字面 +
    plus_raw = f"magnet:?xt=urn:btih:{h}&dn=Running+Man+E650+2160p&tr=https://tr.example/a+b"
    parsed_plus = parse_magnet(plus_raw)
    assert parsed_plus is not None
    assert parsed_plus["name"] == "Running Man E650 2160p"
    assert "a+b" in parsed_plus["magnet"]

    # 百分号编码 xt=urn%3Abtih%3A... 与 Aria2 _extract_unique_btih 完全一致
    pct_raw = f"magnet:?xt=urn%3Abtih%3A{h}&dn=Test.2160p"
    parsed_pct = parse_magnet(pct_raw)
    assert parsed_pct is not None
    assert _extract_unique_btih(parsed_pct["magnet"]) == h


# ── P1-8 & P1-9: Aria2 解锁保护、跳过 removed GID 与非 200 JSON-RPC 错误解析 ──


@pytest.mark.asyncio
async def test_p1_aria2_unlock_preserves_lock_on_rpc_error_and_rpc_parses_non_200_errors(
    tmp_path, monkeypatch
):
    db = SQLiteDatabase(str(tmp_path / "aria2_r2.db"))
    cfg = Aria2Config(
        rpc_url="http://127.0.0.1:6800/jsonrpc",
        secret="s3cr3t",
        save_path="/vol3/1000/Downloads",
        state_db_path=str(tmp_path / "aria2_r2.db"),
    )
    client = Aria2BridgeClient(cfg, db=db)
    try:
        await client._ensure_schema()
        h_lock = "f" * 40
        await client._write_query(
            "INSERT INTO aria2_bindings (endpoint, hash, gid, complete) VALUES (:ep, :h, NULL, 0)",
            {"ep": cfg.rpc_url, "h": h_lock},
        )

        # 桥接不可达时 unlock_pending_binding 抛错且保留 gid IS NULL 占位行
        async def fail_collect(needed_gids=None):
            raise RuntimeError("bridge offline")

        monkeypatch.setattr(client, "_collect_remote_tasks", fail_collect)
        with pytest.raises(RuntimeError, match="bridge offline"):
            await client.unlock_pending_binding(h_lock)
        assert await client._read_query(
            "SELECT gid FROM aria2_bindings WHERE hash=:h", {"h": h_lock}
        ) == [(None,)]

        # 远程仅剩 status="removed" 的旧任务时，不回填已删 GID，允许解锁
        async def removed_only_collect(needed_gids=None):
            return {"deadbeef00000001": {"infoHash": h_lock, "status": "removed"}}

        monkeypatch.setattr(client, "_collect_remote_tasks", removed_only_collect)
        assert await client.unlock_pending_binding(h_lock) is True

        # _rpc 先解析 HTTP 400 JSON-RPC 错误体为 Aria2RPCError
        def handler_400(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                400,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "error": {"code": 1, "message": "GID#abc is not found"},
                },
            )

        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_400))
        with pytest.raises(Aria2RPCError, match="is not found") as exc_info:
            await client._rpc("aria2.tellStatus", ["abc"])
        assert exc_info.value.code == 1
        assert exc_info.value.http_status == 400
        await client._client.aclose()

        # 非 JSON-RPC HTTP 401 转为 Aria2AuthError 且被 _is_pre_submit_auth_rejection 识别
        def handler_401(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text="Unauthorized")

        client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler_401))
        with pytest.raises(Aria2AuthError) as auth_exc:
            await client._rpc("aria2.addUri", [["magnet:?xt=urn:btih:" + h_lock]])
        assert Aria2BridgeClient._is_pre_submit_auth_rejection(auth_exc.value) is True
    finally:
        await client.close()
        await db.dispose()


# ── P1-10 & P2-8: SiteWalker 浏览器救回使用原 target_url 且根页不二次启动浏览器 ──


@pytest.mark.asyncio
async def test_p1_p2_site_walker_rescues_original_target_url_and_avoids_double_browser_root():
    browser_calls: list[str] = []

    class RedirectFailFetcher:
        async def fetch(
            self, url: str, *, allow_browser: bool = True, browser_first: bool = False
        ) -> PageFetch:
            if url == "https://site.example/list":
                return PageFetch(
                    url=url,
                    status=200,
                    html='<a href="https://site.example/thread/1">t1</a>',
                    via="http",
                )
            if not browser_first:
                # HTTP 被 302 重定向到错误页
                return PageFetch(
                    url="https://site.example/cf-error",
                    status=403,
                    reason=FailureReason.BLOCKED,
                    via="http",
                )
            browser_calls.append(url)
            return PageFetch(url=url, status=200, html="magnet:?...", via="browser")

    async def fake_resolver(hostname: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    walker = MagnetPageWalker(
        root_url="https://site.example/list",
        depth=1,
        config=CrawlerConfig(browser_fallback=True),
        fetcher=RedirectFailFetcher(),  # type: ignore[arg-type]
        admission=CrawlTargetAdmission(resolver=fake_resolver),
    )
    events = [ev async for ev in walker.stream()]
    assert browser_calls == ["https://site.example/thread/1"]
    detail_events = [ev for ev in events if not ev.get("is_root")]
    assert len(detail_events) == 1 and detail_events[0]["success"] is True

    # 根页已通过 browser 抓取且无详情链接时，不得再触发第二次 browser 抓取
    root_calls = 0

    class BrowserRootFetcher:
        async def fetch(
            self, url: str, *, allow_browser: bool = True, browser_first: bool = False
        ) -> PageFetch:
            nonlocal root_calls
            root_calls += 1
            return PageFetch(
                url=url, status=200, html="<script>1</script><div>no links</div>", via="browser"
            )

    walker2 = MagnetPageWalker(
        root_url="https://site.example/single",
        depth=1,
        config=CrawlerConfig(browser_fallback=True),
        fetcher=BrowserRootFetcher(),  # type: ignore[arg-type]
        admission=CrawlTargetAdmission(resolver=fake_resolver),
    )
    _ = [ev async for ev in walker2.stream()]
    assert root_calls == 1


# ── P2-1 / P2-2 / P2-3 / P2-4: .env BOM+多行 / retry_job 原子 / 空游标 / persist ──


def test_p2_atomic_update_env_file_handles_bom_and_multiline_quoted_values(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_bytes(b'\xef\xbb\xbfARIA2_SECRET="line1\nline2"\nKEEP_MULTI="a\nb"\nOTHER=ok\n')
    atomic_update_env_file(env_file, {"ARIA2_SECRET": "new_secret"})
    raw = env_file.read_text(encoding="utf-8")
    assert not raw.startswith("\ufeff")
    assert "line1" not in raw and "line2" not in raw
    parsed = dotenv_values(stream=io.StringIO(raw), interpolate=False)
    assert parsed == {"ARIA2_SECRET": "new_secret", "KEEP_MULTI": "a\nb", "OTHER": "ok"}


@pytest.mark.asyncio
async def test_p2_retry_job_atomic_guard_prevents_concurrent_running_overwrite(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "jobs_r2.db"))
    jobs = JobStore(db=db)
    store = InMemoryItemStore()
    try:
        job = CrawlJob(job_id="job-race", url="https://example.com/1", status=JobStatus.error)
        await jobs.create(job)

        # update_if_not_active 对 running 任务原子返回 None
        updated_err = await jobs.update_if_not_active("job-race", status=JobStatus.running)
        assert updated_err is not None and updated_err.status == JobStatus.running
        assert await jobs.update_if_not_active("job-race", status=JobStatus.queued) is None

        svc = IngestService(
            store=store,
            jobs=jobs,
            classifier=None,  # type: ignore[arg-type]
            crawler=None,
            bus=NullBus(),
            discovery=None,  # type: ignore[arg-type]
            classification=None,  # type: ignore[arg-type]
        )
        res = await svc.retry_job("job-race")
        assert res["status"] == "conflict"
        assert (await jobs.get("job-race")).status == JobStatus.running
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_p2_sqlite_keyset_pagination_does_not_loop_on_empty_created_at(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "empty_ts.db"))
    store = SQLiteItemStore(db=db)
    try:
        h1, h2 = "1" * 40, "2" * 40
        await store.add(
            MagnetItem(
                hash=h1,
                name="Normal.2160p",
                magnet=f"magnet:?xt=urn:btih:{h1}",
                created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
            )
        )
        await store.add(
            MagnetItem(
                hash=h2,
                name="DirtyEmpty.2160p",
                magnet=f"magnet:?xt=urn:btih:{h2}",
                created_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
            )
        )
        async with db.write_tx() as conn:
            await conn.execute(
                text("UPDATE magnet_items SET created_at = '' WHERE hash = :h"),
                {"h": h2},
            )

        seen_hashes: list[str] = []
        cursor = None
        for _ in range(5):
            _total, page_items, next_cursor, _counts = await store.query_items_page(
                limit=1, cursor=cursor, order="newest"
            )
            seen_hashes.extend(item.hash for item in page_items)
            cursor = next_cursor
            if cursor is None:
                break
        assert seen_hashes == [h1, h2]
        assert cursor is None
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_p2_qbit_runtime_closes_new_client_when_persist_raises_value_error():
    closed = False

    class FakeAria2:
        def __init__(self, cfg: Aria2Config):
            self.config = cfg

        async def ping(self) -> bool:
            return True

        async def close(self) -> None:
            nonlocal closed
            closed = True

    old_cfg = Aria2Config(rpc_url="http://127.0.0.1:6800/jsonrpc", secret="", save_path="")
    new_cfg = Aria2Config(rpc_url="http://127.0.0.1:6801/jsonrpc", secret="s", save_path="")
    rt = QBitRuntime(
        target=QBitReplacementTarget(qbit=FakeAria2(old_cfg)),  # type: ignore[arg-type]
        client_factory=lambda *, config: FakeAria2(config),  # type: ignore[arg-type]
    )

    def bad_persist(_cfg: Aria2Config) -> None:
        raise ValueError("roundtrip failed")

    with pytest.raises(ValueError, match="roundtrip failed"):
        await rt._replace_config(new_cfg, bad_persist, lambda _c: None)
    assert closed is True


# ── P2-6 / P2-7 / P2-9: 分类器、种子兼容安全与页面超时/字符集容错 ─────────────


def test_p2_classifier_preserves_explicit_other_and_4k_movies():
    eng = LocalClassificationEngine()
    assert eng.classify_name("UFC.2024.05.12.Main.Event.2160p.WEB-DL")["category"] == "其他"
    assert eng.classify_name("NBA.2024.05.12.Game.4.2160p")["category"] == "其他"
    assert eng.classify_name("Coursera.2024.01.15.Python.Course")["category"] == "其他"
    assert (
        eng.classify_name("Oppenheimer.2023.REPACK.2160p.UHD.BluRay.REMUX.HEVC.DTS-HD.MA.5.1")[
            "category"
        ]
        == "电影"
    )
    assert eng.classify_name("Dune.Part.Two.2024.2160p.WEB-DL.H265.AAC-GROUP")["category"] == "电影"
    assert (
        eng.classify_name("Interstellar.2014.2160p.UHD.BluRay.REMUX.FLAC.5.1")["category"] == "电影"
    )
    assert eng.classify_name("The.Imitation.Game.2014.2160p.BluRay.x265")["category"] == "电影"
    # 纯游戏 repack 与纯 FLAC 无损专辑仍正确归类
    assert eng.classify_name("Cyberpunk.2077.FitGirl.Repack")["category"] == "游戏"
    assert eng.classify_name("Pink.Floyd.Dark.Side.Of.The.Moon.FLAC")["category"] == "音乐"


def test_p2_torrent_gbk_utf8_bep47_padding_and_private_tracker_filtering():
    # GBK name + 合法 name.utf-8
    tor_gbk = _bencode(
        {
            b"info": {
                b"name": "中文测试.mkv".encode("gbk"),
                b"name.utf-8": "中文测试.mkv".encode("utf-8"),
                b"piece length": 16384,
                b"pieces": b"a" * 20,
                b"length": 100,
            }
        }
    )
    mag_gbk = torrent_to_magnet(tor_gbk)
    assert "dn=%E4%B8%AD%E6%96%87%E6%B5%8B%E8%AF%95.mkv" in mag_gbk

    # BEP 52 hybrid 多个同尺寸 BEP 47 padding 文件允许重复 .pad 路径
    tor_pad = _bencode(
        {
            b"info": {
                b"name": b"HybridPack",
                b"piece length": 16384,
                b"pieces": b"b" * 40,
                b"files": [
                    {b"length": 1000, b"path": [b"a.mkv"]},
                    {b"length": 15384, b"path": [b".pad", b"15384"], b"attr": b"p"},
                    {b"length": 1000, b"path": [b"b.mkv"]},
                    {b"length": 15384, b"path": [b".pad", b"15384"], b"attr": b"p"},
                ],
            }
        }
    )
    assert torrent_to_magnet(tor_pad).startswith("magnet:?xt=urn:btih:")

    # 私网/元数据/port=0/无端口 UDP Tracker 全部过滤，合法公网 Tracker 保留
    tor_tr = _bencode(
        {
            b"announce": b"http://127.0.0.1:8899/api/status",
            b"announce-list": [
                [b"http://169.254.169.254/latest/meta-data/"],
                [b"http://127\xe3\x80\x820\xe3\x80\x820\xe3\x80\x821:8899/a"],
                [b"udp://tracker.example.com/announce"],
                [b"http://tracker.example.com:0/announce"],
                [b"udp://tracker.example.com:6969/announce"],
            ],
            b"info": {
                b"name": b"test.mkv",
                b"piece length": 16384,
                b"pieces": b"c" * 20,
                b"length": 100,
            },
        }
    )
    mag_tr = torrent_to_magnet(tor_tr)
    assert "127.0.0.1" not in mag_tr
    assert "169.254.169.254" not in mag_tr
    assert "tracker.example.com%3A0" not in mag_tr
    assert "tracker.example.com%3A6969" in mag_tr


@pytest.mark.asyncio
async def test_p2_page_fetch_browser_timeout_and_invalid_charset():
    assert _safe_decode(b"<html>ok</html>", "gb2312-invalid-charset") == "<html>ok</html>"

    fetcher = PageFetcher(CrawlerConfig(timeout=1, max_retries=0))
    fetcher._ensure_browser = AsyncMock(  # type: ignore[method-assign]
        side_effect=TimeoutError("Page.goto: Timeout 1000ms exceeded.")
    )
    res = await fetcher._browser_fetch("https://example.com/")
    assert res.reason == FailureReason.TIMEOUT


# ── P1/P2 前端 item_state.js 回归（version=0、纯 isStaleEvent、preserveHashes）─


def test_p1_p2_frontend_item_state_zero_version_pure_stale_check_and_preserve_hashes():
    script = """
    global.window = global;
    require('./static/item_state.js');
    const MagnetItemState = window.MagnetItemState;
    const state = new MagnetItemState();

    const p0 = state.parseVersion(0);
    const pMissing = state.parseVersion(null);
    const okV0 = state.upsert({ hash: 'H0', name: 'Zero', status: 'pending', version: 0, updated_at: '2026-12-29T03:00:00+00:00' });
    const okV1 = state.upsert({ hash: 'H0', name: 'One', status: 'downloading', version: 1, updated_at: '2026-12-29T03:00:00+00:00' });
    const rejV0 = state.upsert({ hash: 'H0', name: 'OldZero', status: 'pending', version: 0, updated_at: '2026-12-29T03:00:05+00:00' });

    // isStaleEvent 必须是纯只读，不能污染 seenVersion
    const staleCheck = state.isStaleEvent({ hash: 'H0', version: 5, updated_at: '2026-12-29T03:00:10+00:00' });
    const seenAfterCheck = state.seenVersion.get('H0');

    // setPage({ preserveHashes }) 保留在途期间 WS 新增的条目
    state.upsert({ hash: 'WS_NEW', name: 'Fresh', status: 'pending', version: 0, updated_at: '2026-12-29T03:01:00+00:00' });
    state.setPage([{ hash: 'H0', name: 'One', status: 'downloading', version: 1, updated_at: '2026-12-29T03:00:00+00:00' }], { preserveHashes: new Set(['WS_NEW']) });

    console.log(JSON.stringify({
      p0, pMissing, okV0, okV1, rejV0, staleCheck, seenAfterCheck,
      hasWsNew: state.items.has('WS_NEW'),
      h0Status: state.items.get('H0').status,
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
        "p0": 0,
        "pMissing": -1,
        "okV0": True,
        "okV1": True,
        "rejV0": False,
        "staleCheck": False,
        "seenAfterCheck": 1,
        "hasWsNew": True,
        "h0Status": "downloading",
    }


# ── P2/P3 Deploy lib_env & 脱敏补全回归 ───────────────────────────────────────


def test_p2_p3_lib_env_list_keys_sanitize_proxies_and_secret_redaction():
    lib_env = _load_module("deploy_lib_env_r2", "deploy/lib_env.py")

    keys = lib_env.list_dotenv_keys("export FOO=1\nBAR=2\nexport FOO=3\n# BAZ=4\n")
    assert keys == ["FOO", "BAR"]

    cleaned, dropped = lib_env.sanitize_trusted_proxy_ips("127.0.0.1, * , ::0/0, 172.16.0.0/12")
    assert cleaned == "127.0.0.1,172.16.0.0/12"
    assert dropped == ["*", "::0/0"]

    # socks5/ws URL userinfo 与 camelCase 敏感键脱敏
    assert "topSecret99" not in redact_secrets("socks5h://proxyUser:topSecret99@proxy.example:1080")
    assert "topSecret99" not in redact_secrets("wss://u:topSecret99@nas.example/ws")

    eh = ErrorHandler()
    eh.record(
        ErrorCategory.NETWORK,
        ErrorSeverity.WARNING,
        "err",
        details={
            "aria2Secret": "myAria2SecretValue",
            "accessToken": "myAccessTokenValue",
            "tokenCount": 42,
        },
    )
    dumped = json.dumps([e.to_dict() for e in eh.get_recent_errors()], ensure_ascii=False)
    assert "myAria2SecretValue" not in dumped
    assert "myAccessTokenValue" not in dumped
    assert "42" in dumped
