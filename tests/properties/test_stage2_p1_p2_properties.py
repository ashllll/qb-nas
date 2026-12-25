"""Stage 2（核心后端数据层、安全准入与服务链路 P1/P2）全量属性测试（Hypothesis）。

覆盖每一个 Stage 2 修复的缺陷不变量：
- P1-1: Host 严格解析（防 [::1]garbage/十进制IP/路径）、(scheme,host,port) 三元组与 ws/wss 归一、CORS 白名单优先 Sec-Fetch-Site
- P1-2: NAT64 / CGNAT / 6to4 / Teredo / trailing-dot localhost / 非规范 IPv4 SSRF 拦截
- P1-4: SQLiteDatabase (SQLAlchemy Core Async + aiosqlite) PRAGMA/WAL/共享引擎热替换所有权不变量、前缀范围查询、ON CONFLICT DO NOTHING
- P1-5: 乐观锁 version 严格递增与过期版本拒写、category_locked 保护手动分类、recover_interrupted 回收 classifying 且保持 adding→error
- P1-6: .env 原子去重更新逐字符往返、SecretStr 永不以明文进 repr/str 且 read_secret 精确还原
- P1-7: Aria2BridgeClient _save_dir 拦截 /volN/ 越界逃逸、未决占位人工解锁不影响有效 GID
- P1-8: parse_trackers 拦截私网/port0/UDP缺端口/反斜杠/控制字符；augment RFC 3986 `+`/`%252B` 保真且受 30 条 / 4096 字节硬上限
- P1-10: SiteAuth TypeAdapter + SimpleCookie 对任意畸形 JSON/Cookie 永不崩溃
- P1-11: CachedProbe 代际号防止 invalidate 后旧在途探测回写中毒
- P1-12: infohash 绝不截断超长串；magnet_parser 保留括号与乱序参数；torrent.py 展示名放行 `:` 且路径段恒禁 `:/\\..`
- P2-2: RedactingFormatter 大小写不敏感全量脱敏
- P2-5: pathvalidate _safe_fs_segment 对任意 Unicode/Windows 保留字/纯点空格均产安全单段名
- P2-6: KeywordCategoryRecognizer Pydantic StrictStr 拒绝空串与非字符串
"""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import pytest
from dotenv import dotenv_values
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import SecretStr

from magnet_harvester.aria2_client import Aria2BridgeClient
from magnet_harvester.bus import NullBus
from magnet_harvester.classifier.keyword_recognizer import KeywordCategoryRecognizer
from magnet_harvester.config import Aria2Config, Settings, read_secret
from magnet_harvester.db import SQLiteDatabase
from magnet_harvester.jobs import JobStore
from magnet_harvester.logger import redact_secrets
from magnet_harvester.magnet_parser import extract_from_text, parse_magnet
from magnet_harvester.models import MagnetItem, TaskStatus
from magnet_harvester.qbit_client.paths import _resolve_relative_save_path, _safe_fs_segment
from magnet_harvester.services.probe import CachedProbe
from magnet_harvester.services.site_auth import parse_site_cookies
from magnet_harvester.services.trackers import (
    MAX_MAGNET_TRACKERS,
    MAX_MAGNET_URI_BYTES,
    TrackerService,
    parse_trackers,
)
from magnet_harvester.store import AsyncItemStore, InMemoryItemStore, SQLiteItemStore
from magnet_harvester.transitions import ClassificationTransitions, DownloadTransitions
from magnet_harvester.utils import auth as auth_mod
from magnet_harvester.utils.atomic_io import atomic_update_env_file
from magnet_harvester.utils.auth import host_allowed, origin_allowed
from magnet_harvester.utils.infohash import extract_btih, normalize_infohash
from magnet_harvester.utils.torrent import torrent_to_magnet
from magnet_harvester.utils.url_validator import URLValidationError, validate_crawl_url


def _bencode(obj) -> bytes:
    if isinstance(obj, int):
        return f"i{obj}e".encode("ascii")
    if isinstance(obj, bytes):
        return f"{len(obj)}:".encode("ascii") + obj
    if isinstance(obj, list):
        return b"l" + b"".join(_bencode(x) for x in obj) + b"e"
    if isinstance(obj, dict):
        items = sorted(obj.items(), key=lambda kv: kv[0])
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(obj))


# ─────────────────────────────────────────────────────────────
# P1-1: Host / Origin / WS 协议三元组与 CORS 白名单优先
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(
    malformed=st.one_of(
        st.just("[::1]garbage"),
        st.just("[::1]:99999"),
        st.just("127.0.0.1:99999"),
        st.just("localhost/evil"),
        st.just("user@localhost"),
        st.just("2130706433"),
        st.just("evil.example.com"),
        st.text(alphabet="0123456789", min_size=1, max_size=12),
    )
)
def test_p1_1_host_allowed_rejects_malformed_and_decimal_hosts_property(malformed: str) -> None:
    assert host_allowed(malformed) is False


@settings(max_examples=80, deadline=None)
@given(
    req_scheme=st.sampled_from(["http", "https", "ws", "wss"]),
    origin_scheme=st.sampled_from(["http", "https"]),
    port=st.sampled_from([80, 443, 8899, 9000]),
)
def test_p1_1_origin_3tuple_and_ws_scheme_normalization_property(
    req_scheme: str,
    origin_scheme: str,
    port: int,
) -> None:
    expected_scheme = {"ws": "http", "wss": "https"}.get(req_scheme, req_scheme)
    host = f"192.168.1.5:{port}"
    origin = f"{origin_scheme}://192.168.1.5:{port}"
    headers = {"host": host, "origin": origin}
    assert origin_allowed(headers, req_scheme) is (origin_scheme == expected_scheme)


@settings(max_examples=40, deadline=None)
@given(
    bad_origin=st.one_of(
        st.just("http://[::1]:badport"),
        st.just("http://user:pass@localhost:8899"),
        st.just("javascript:alert(1)"),
        st.just("null"),
        st.text(min_size=1, max_size=30).map(lambda s: f"http://[::1]:{s}"),
    )
)
def test_p1_1_malformed_origin_never_raises_and_returns_false_property(bad_origin: str) -> None:
    headers = {"host": "127.0.0.1:8899", "origin": bad_origin}
    assert origin_allowed(headers, "http") is False


def test_p1_1_cors_whitelist_precedes_sec_fetch_site() -> None:
    prev = auth_mod.settings
    auth_mod.settings = Settings(
        _env_file=None,
        CORS_ALLOWED_ORIGINS="https://panel.example.com/",
    )
    try:
        headers = {
            "host": "192.168.1.5:8899",
            "origin": "https://panel.example.com",
            "sec-fetch-site": "cross-site",
        }
        assert origin_allowed(headers, "http") is True
    finally:
        auth_mod.settings = prev


# ─────────────────────────────────────────────────────────────
# P1-2: NAT64 / CGNAT / 6to4 / Teredo / localhost. / 非规范 IPv4
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(
    unsafe_host=st.one_of(
        st.builds(
            lambda b, c, d: f"100.{b}.{c}.{d}",
            st.integers(64, 127),
            st.integers(0, 255),
            st.integers(1, 254),
        ),
        st.just("[64:ff9b::127.0.0.1]"),
        st.just("[64:ff9b:1::10.0.0.1]"),
        st.just("[2002:7f00:0001::1]"),
        st.just("[2001:0000:4136:e378:8000:63bf:3fff:fdd2]"),
        st.just("localhost."),
        st.just("sub.localhost"),
        st.just("sub.localhost."),
        st.just("2130706433"),
        st.just("0x7f000001"),
        st.just("127.1"),
        st.just("198.18.1"),
    ),
    allow_fake_ip=st.booleans(),
)
def test_p1_2_ssrf_blocks_nat64_cgnat_noncanonical_ipv4_and_localhost_property(
    unsafe_host: str,
    allow_fake_ip: bool,
) -> None:
    with pytest.raises(URLValidationError):
        validate_crawl_url(f"http://{unsafe_host}/secret", allow_fake_ip=allow_fake_ip)


# ─────────────────────────────────────────────────────────────
# P1-4: SQLiteDatabase PRAGMAs / 共享引擎热替换所有权 / 范围前缀 / ON CONFLICT
# ─────────────────────────────────────────────────────────────


def test_p1_4_sqlite_database_pragmas_and_shared_ownership_invariant() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "shared.db"
            shared_db = SQLiteDatabase(db_path)
            try:
                await shared_db.ensure_initialized()
                async with shared_db.read_tx() as conn:
                    assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar() == 5000
                    assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
                    assert (await conn.exec_driver_sql("PRAGMA synchronous")).scalar() == 1
                    assert (
                        str((await conn.exec_driver_sql("PRAGMA journal_mode")).scalar()).lower()
                        == "wal"
                    )

                store = AsyncItemStore(SQLiteItemStore(db_path, db=shared_db))
                jobs = JobStore(db_path, db=shared_db)
                client = Aria2BridgeClient(
                    Aria2Config(
                        rpc_url="http://nas.test:6800/jsonrpc",
                        secret="sec",
                        save_path="/vol1/Download",
                        state_db_path=str(db_path),
                    ),
                    db=shared_db,
                )
                h = "a" * 40
                assert await store.add(
                    MagnetItem(hash=h, name="ok", magnet=f"magnet:?xt=urn:btih:{h}")
                )
                # 热替换关闭旧客户端绝不得销毁共享引擎！
                await client.close()
                assert await store.get(h) is not None
                first = await jobs.a_record_event(
                    event_id="ev-1", kind="magnet", value_hash="vh1", status="accepted", item_id=h
                )
                second = await jobs.a_record_event(
                    event_id="ev-1", kind="magnet", value_hash="vh2", status="rejected", item_id=""
                )
                assert second.status == first.status == "accepted"
                assert second.value_hash == "vh1"
            finally:
                await shared_db.dispose()

    asyncio.run(_run())


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    hashes=st.lists(
        st.text(alphabet="0123456789abcdef", min_size=40, max_size=40),
        min_size=1,
        max_size=12,
        unique=True,
    ),
    prefix_len=st.integers(min_value=1, max_value=12),
)
def test_p1_4_sqlite_prefix_range_query_matches_exact_prefix_set_property(
    hashes: list[str],
    prefix_len: int,
) -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as td:
            db = SQLiteDatabase(Path(td) / "p.db")
            try:
                store = AsyncItemStore(SQLiteItemStore(Path(td) / "p.db", db=db))
                for h in hashes:
                    await store.add(
                        MagnetItem(hash=h, name=h[:8], magnet=f"magnet:?xt=urn:btih:{h}")
                    )
                prefix = hashes[0][:prefix_len]
                expected = {h for h in hashes if h.lower().startswith(prefix.lower())}
                got = set(await store.get_hashes_by_prefix(prefix))
                assert got == expected
                # 大小写无关也能命中
                got_upper = set(await store.get_hashes_by_prefix(prefix.upper()))
                assert got_upper == expected
            finally:
                await db.dispose()

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P1-5: 乐观锁 CAS 版本、category_locked 与 recover_interrupted
# ─────────────────────────────────────────────────────────────


@settings(max_examples=40, deadline=None)
@given(updates=st.integers(min_value=1, max_value=12))
def test_p1_5_optimistic_lock_version_increments_and_rejects_stale_cas_property(
    updates: int,
) -> None:
    async def _run() -> None:
        store = AsyncItemStore(InMemoryItemStore())
        h = "b" * 40
        await store.add(MagnetItem(hash=h, name="vtest", magnet=f"magnet:?xt=urn:btih:{h}"))
        for step in range(updates):
            current = await store.get(h)
            assert current is not None and current.version == step
            # 错误版本必被拒
            assert await store.update(h, expected_version=step + 99, progress=10.0) is None
            # 正确版本必成功且版本 +1
            updated = await store.update(h, expected_version=step, progress=float(step % 100))
            assert updated is not None and updated.version == step + 1

    asyncio.run(_run())


@settings(max_examples=25, deadline=None)
@given(
    adding_n=st.integers(min_value=0, max_value=5),
    classifying_n=st.integers(min_value=0, max_value=5),
)
def test_p1_5_recover_interrupted_recovers_classifying_and_preserves_adding_error_property(
    adding_n: int,
    classifying_n: int,
) -> None:
    async def _run() -> None:
        store = AsyncItemStore(InMemoryItemStore())
        downloads = DownloadTransitions(store=store, bus=NullBus())
        adding_hashes = [f"1{i:039x}" for i in range(adding_n)]
        classifying_hashes = [f"2{i:039x}" for i in range(classifying_n)]
        for h in adding_hashes:
            await store.add(
                MagnetItem(
                    hash=h, name="a", magnet=f"magnet:?xt=urn:btih:{h}", status=TaskStatus.adding
                )
            )
        for h in classifying_hashes:
            await store.add(
                MagnetItem(
                    hash=h,
                    name="c",
                    magnet=f"magnet:?xt=urn:btih:{h}",
                    status=TaskStatus.classifying,
                )
            )
        recovered = await downloads.recover_interrupted()
        assert recovered == adding_n + classifying_n
        for h in adding_hashes:
            item = await store.get(h)
            assert item is not None
            assert item.status == TaskStatus.error
            assert item.torrent_state == "submit_interrupted"
        for h in classifying_hashes:
            item = await store.get(h)
            assert item is not None
            assert item.status == TaskStatus.pending

    asyncio.run(_run())


@settings(max_examples=30, deadline=None)
@given(category=st.text(min_size=1, max_size=24).filter(lambda s: s.strip() != ""))
def test_p1_5_manually_classified_locks_category_and_sets_safe_save_path_property(
    category: str,
) -> None:
    async def _run() -> None:
        store = AsyncItemStore(InMemoryItemStore())
        cls_t = ClassificationTransitions(store=store, bus=NullBus())
        h = "c" * 40
        await store.add(MagnetItem(hash=h, name="demo", magnet=f"magnet:?xt=urn:btih:{h}"))
        assert await cls_t.manually_classified(h, category) is True
        item = await store.get(h)
        assert item is not None
        assert item.category == category
        assert item.category_locked is True
        assert item.save_path == _safe_fs_segment(category)

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P1-6: .env 原子去重写入往返与 SecretStr 脱敏不变量
# ─────────────────────────────────────────────────────────────


@settings(max_examples=50, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    secret=st.text(
        alphabet=st.characters(
            blacklist_categories=("Cs",),
            blacklist_characters="\x00\r\n",
        ),
        min_size=0,
        max_size=60,
    ),
    dup_count=st.integers(min_value=1, max_value=4),
)
def test_p1_6_env_atomic_update_dedupes_and_roundtrips_verbatim_property(
    secret: str,
    dup_count: int,
) -> None:
    with tempfile.TemporaryDirectory() as td:
        env_path = Path(td) / ".env"
        # 故意构造重复同名键
        initial = "# header\n" + "".join(f"ARIA2_SECRET=old_{i}\n" for i in range(dup_count))
        env_path.write_text(initial, encoding="utf-8")

        atomic_update_env_file(env_path, {"ARIA2_SECRET": secret, "OTHER_KEY": "v1"})
        parsed = dotenv_values(env_path, encoding="utf-8", interpolate=False)
        assert parsed["ARIA2_SECRET"] == secret
        assert parsed["OTHER_KEY"] == "v1"
        # 写后无重复键、无 .tmp 残留
        lines = env_path.read_text(encoding="utf-8").splitlines()
        secret_lines = [ln for ln in lines if ln.startswith("ARIA2_SECRET=")]
        assert len(secret_lines) == 1
        assert list(Path(td).glob("*.tmp")) == []


@settings(max_examples=50, deadline=None)
@given(
    secret=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd")),
        min_size=6,
        max_size=32,
    )
)
def test_p1_6_secret_str_never_leaks_and_read_secret_recovers_exact_property(secret: str) -> None:
    s = Settings(_env_file=None, API_KEY=secret, ARIA2_SECRET=secret)
    assert isinstance(s.API_KEY, SecretStr)
    assert isinstance(s.ARIA2_SECRET, SecretStr)
    assert secret not in str(s.API_KEY)
    assert secret not in repr(s.API_KEY)
    assert secret not in repr(s)
    assert read_secret(s.API_KEY) == secret
    assert read_secret(s.ARIA2_SECRET) == secret
    assert read_secret(secret) == secret
    assert read_secret(None) == ""


# ─────────────────────────────────────────────────────────────
# P1-7: Aria2BridgeClient _save_dir 拦截 /volN/ 越界逃逸
# ─────────────────────────────────────────────────────────────


@settings(max_examples=40, deadline=None)
@given(
    vol=st.integers(min_value=1, max_value=9),
    sub=st.sampled_from(["etc", "other", "root", "secrets"]),
)
def test_p1_7_aria2_save_dir_blocks_absolute_vol_escape_property(vol: int, sub: str) -> None:
    async def _run() -> None:
        client = Aria2BridgeClient(
            Aria2Config(
                rpc_url="http://nas.test:6800/jsonrpc",
                secret="s",
                save_path="/vol3/1000/Download",
                state_db_path=":memory:",
            )
        )
        try:
            with pytest.raises(ValueError):
                await client._save_dir("电影", f"/vol{vol}/{sub}")
        finally:
            await client.close()

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P1-8: parse_trackers 安全过滤 + augment `+`/`%252B` 保真与硬上限
# ─────────────────────────────────────────────────────────────


@settings(max_examples=60, deadline=None)
@given(
    bad_tracker=st.one_of(
        st.just("http://127.0.0.1:6969/announce"),
        st.just("http://169.254.169.254/latest/meta-data"),
        st.just("http://10.0.0.1:80/announce"),
        st.just("http://192.168.1.1:80/announce"),
        st.just("http://[::1]:6969/announce"),
        st.just("http://[64:ff9b::10.0.0.1]:80/announce"),
        st.just("udp://tracker.example/announce"),  # UDP 缺端口
        st.just("http://tracker.example:0/announce"),  # port == 0
        st.just("https://tracker.example/a\\b"),  # 反斜杠
        st.just("https://tracker.example/\x07bell"),  # Cc 控制字符
    )
)
def test_p1_8_parse_trackers_rejects_ssrf_and_malformed_entries_property(bad_tracker: str) -> None:
    assert parse_trackers(bad_tracker) == []


@settings(max_examples=40, deadline=None)
@given(extra_count=st.integers(min_value=1, max_value=80))
def test_p1_8_tracker_augment_preserves_plus_and_enforces_hard_caps_property(
    extra_count: int,
) -> None:
    svc = TrackerService(None, enabled=True)
    plus_tracker = "https://tracker.example/a+b/announce"
    encoded_double = "https://tracker.example/x%2By/announce"
    svc.trackers = [
        plus_tracker,
        encoded_double,
        *(f"https://t{i}.example.org:6969/announce" for i in range(extra_count)),
    ]
    magnet = (
        f"magnet:?xt=urn:btih:{'a' * 40}"
        f"&tr={quote(plus_tracker, safe='')}"
        f"&tr=https%3A%2F%2Ftracker.example%2Fx%252By%2Fannounce"
    )
    out = svc.augment(magnet)
    assert len(out.encode("utf-8")) <= MAX_MAGNET_URI_BYTES
    trs = [
        unquote(part.partition("=")[2])
        for part in urlsplit(out).query.split("&")
        if part.startswith("tr=")
    ]
    assert len(trs) <= MAX_MAGNET_TRACKERS
    # `+` 必须精确去重且 `%252B` 不被二次解码为 `+`
    assert trs.count(plus_tracker) == 1
    assert trs.count(encoded_double) == 1


# ─────────────────────────────────────────────────────────────
# P1-10: SiteAuth TypeAdapter + SimpleCookie 永不崩溃
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(raw=st.text(min_size=0, max_size=120))
def test_p1_10_parse_site_cookies_never_crashes_and_returns_str_dict_property(raw: str) -> None:
    result = parse_site_cookies(raw)
    assert isinstance(result, dict)
    for k, v in result.items():
        assert isinstance(k, str) and isinstance(v, str)


# ─────────────────────────────────────────────────────────────
# P1-11: CachedProbe 代际号防止 invalidate 后旧探测回写中毒
# ─────────────────────────────────────────────────────────────


def test_p1_11_cached_probe_generation_prevents_stale_writeback() -> None:
    async def _run() -> None:
        probe = CachedProbe(ttl=60.0, timeout=2.0)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_old_probe() -> bool:
            entered.set()
            await release.wait()
            return False

        t = asyncio.create_task(probe.read(slow_old_probe))
        await entered.wait()
        probe.invalidate()
        release.set()
        assert await t is False
        # 旧探测结果因代际号过期绝不能写入缓存，下一次探测必须立即穿透
        called = False

        async def fresh_probe() -> bool:
            nonlocal called
            called = True
            return True

        assert await probe.read(fresh_probe) is True
        assert called is True

    asyncio.run(_run())


# ─────────────────────────────────────────────────────────────
# P1-12: infohash 不截断超长串 / magnet_parser 保留括号 / torrent `:` 分离
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(
    overlong_hex=st.text(alphabet="0123456789abcdef", min_size=41, max_size=64),
    bad_len_b32=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", min_size=33, max_size=39),
)
def test_p1_12_infohash_never_silently_truncates_overlong_tokens_property(
    overlong_hex: str,
    bad_len_b32: str,
) -> None:
    assert normalize_infohash(overlong_hex) is None
    assert normalize_infohash(f"magnet:?xt=urn:btih:{overlong_hex}") is None
    assert extract_btih(f"magnet:?xt=urn:btih:{overlong_hex}&dn=X") is None
    assert normalize_infohash(f"magnet:?xt=urn:btih:{bad_len_b32}") is None


@settings(max_examples=50, deadline=None)
@given(
    h=st.text(alphabet="0123456789abcdef", min_size=40, max_size=40),
    year=st.integers(min_value=1980, max_value=2030),
)
def test_p1_12_magnet_parser_preserves_parens_and_reordered_params_property(
    h: str,
    year: int,
) -> None:
    raw = f"magnet:?dn=Movie.({year}).2160p.UHD&xt=urn:btih:{h}"
    parsed = parse_magnet(raw)
    assert parsed is not None
    assert parsed["hash"] == h.upper()
    assert f"({year}).2160p" in parsed["name"]

    html_snippet = f'<a href="{raw}">dl</a>'
    extracted = extract_from_text(html_snippet)
    assert len(extracted) == 1
    assert extracted[0]["hash"] == h.upper()
    assert f"({year}).2160p" in extracted[0]["name"]


@settings(max_examples=30, deadline=None)
@given(
    title=st.from_regex(r"[A-Za-z0-9 ]{2,12}: [A-Za-z0-9 ]{2,12}", fullmatch=True),
)
def test_p1_12_torrent_allows_colon_in_display_name_but_blocks_in_file_path_property(
    title: str,
) -> None:
    good_info = {
        b"name": title.encode("utf-8"),
        b"piece length": 16384,
        b"pieces": hashlib.sha1(b"x").digest(),
        b"length": 100,
    }
    magnet = torrent_to_magnet(_bencode({b"info": good_info}))
    assert magnet.startswith("magnet:?xt=urn:btih:")

    bad_path_info = {
        b"name": b"SafeDir",
        b"piece length": 16384,
        b"pieces": hashlib.sha1(b"x").digest(),
        b"files": [{b"length": 100, b"path": [b"sub", title.encode("utf-8")]}],
    }
    with pytest.raises(ValueError):
        torrent_to_magnet(_bencode({b"info": bad_path_info}))


# ─────────────────────────────────────────────────────────────
# P2-2: RedactingFormatter 大小写不敏感全量脱敏
# ─────────────────────────────────────────────────────────────


@settings(max_examples=80, deadline=None)
@given(
    prefix=st.sampled_from(
        [
            "api_key=",
            "API_KEY=",
            "Api_Key=",
            "X-API-Key: ",
            "x-api-key:",
            "Authorization: Bearer ",
            "authorization: basic ",
            "token:",
            "TOKEN:",
        ]
    ),
    secret=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd")),
        min_size=6,
        max_size=24,
    ),
)
def test_p2_2_redact_secrets_is_case_insensitive_property(prefix: str, secret: str) -> None:
    line = f"req failed with {prefix}{secret} on /ws"
    redacted = redact_secrets(line)
    assert secret not in redacted
    assert "***" in redacted


# ─────────────────────────────────────────────────────────────
# P2-5: pathvalidate _safe_fs_segment 跨平台路径安全不变量
# ─────────────────────────────────────────────────────────────


@settings(max_examples=120, deadline=None)
@given(
    raw=st.one_of(
        st.text(min_size=0, max_size=60),
        st.sampled_from([". .", ". .. .", "..", ".", "CON", "NUL", "a/b\\c:d", "x\x00y", "   "]),
    )
)
def test_p2_5_safe_fs_segment_universal_invariants_property(raw: str) -> None:
    seg = _safe_fs_segment(raw)
    assert seg != ""
    assert seg not in {".", ".."}
    assert not seg.startswith((" ", "."))
    assert not seg.endswith((" ", "."))
    assert not any(c in seg for c in '/\\:*?"<>|')
    assert not any(ord(c) < 32 or ord(c) == 127 for c in seg)
    # 拼入基础目录绝不逃逸
    resolved = _resolve_relative_save_path("/vol3/1000/Download", seg)
    assert resolved.startswith("/vol3/1000/Download/")


# ─────────────────────────────────────────────────────────────
# P2-6: KeywordCategoryRecognizer Pydantic StrictStr 抗畸形输入
# ─────────────────────────────────────────────────────────────


@settings(max_examples=40, deadline=None)
@given(
    bad_entries=st.lists(
        st.sampled_from(
            [
                {"keyword": "", "category": "电影"},
                {"keyword": "   ", "category": "电影"},
                {"keyword": 123, "category": "电影"},
                {"keyword": "Valid", "category": ""},
                {"keyword": "Valid", "category": None},
                {"keyword": ["a"], "category": "电影"},
            ]
        ),
        min_size=1,
        max_size=10,
    )
)
def test_p2_6_keyword_recognizer_rejects_empty_and_non_string_rules_property(
    bad_entries: list[dict],
) -> None:
    rec = KeywordCategoryRecognizer.from_keywords(bad_entries)
    assert rec.recognize("Some.Random.Title.2160p") is None
    assert rec.recognize("") is None


# ─────────────────────────────────────────────────────────────
# P1-1 补充回归：认证失败限流器跨独立事件循环绝不报 bound to a different event loop
# ─────────────────────────────────────────────────────────────


@settings(max_examples=15, deadline=None)
@given(
    client_ip=st.sampled_from(["127.0.0.1", "192.168.1.42", "10.0.0.7", "::1"]),
    loop_count=st.integers(min_value=2, max_value=5),
)
def test_p1_1_auth_rate_limiter_event_loop_agnostic_property(
    client_ip: str,
    loop_count: int,
) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from magnet_harvester.config import settings as app_settings

    auth_mod.reset_auth_rate_limiter()
    prev_mode = app_settings.AUTH_MODE
    try:
        app_settings.AUTH_MODE = "strict"
        fake_ctx = SimpleNamespace(
            runtime=SimpleNamespace(api_key="expected-secret"),
        )
        fake_request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(ctx=fake_ctx)),
            headers={"host": "127.0.0.1:8899", "x-api-key": "wrong-key"},
            url=SimpleNamespace(scheme="http"),
            method="POST",
            client=SimpleNamespace(host=client_ip),
        )
        for _ in range(loop_count):
            loop = asyncio.new_event_loop()
            try:
                with pytest.raises(HTTPException) as exc_info:
                    loop.run_until_complete(auth_mod.require_api_key(fake_request))
                assert exc_info.value.status_code == 401
            finally:
                loop.close()
    finally:
        app_settings.AUTH_MODE = prev_mode
        auth_mod.reset_auth_rate_limiter()
