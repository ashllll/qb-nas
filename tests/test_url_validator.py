"""Tests for URL validation to prevent SSRF attacks."""

from __future__ import annotations

import pytest

from magnet_harvester.utils.url_validator import (
    CrawlTargetAdmission,
    URLValidationError,
    validate_crawl_url,
)


class TestValidateCrawlUrl:
    """Red: test URL validation rules for SSRF prevention."""

    def test_accepts_valid_http_url(self):
        assert validate_crawl_url("http://example.com/page") is True

    def test_accepts_valid_https_url(self):
        assert validate_crawl_url("https://example.com/page") is True

    def test_rejects_file_protocol(self):
        with pytest.raises(URLValidationError, match="Unsupported protocol"):
            validate_crawl_url("file:///etc/passwd")

    def test_rejects_ftp_protocol(self):
        with pytest.raises(URLValidationError, match="Unsupported protocol"):
            validate_crawl_url("ftp://example.com/file")

    def test_rejects_localhost(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://localhost:8080")

    def test_rejects_127_0_0_1(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://127.0.0.1:8080")

    def test_rejects_192_168_x_x(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://192.168.1.100:8080")

    def test_rejects_10_0_0_0(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://10.0.0.1")

    def test_rejects_172_16_0_0(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://172.16.0.1")

    def test_rejects_169_254_link_local(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://169.254.1.1")

    def test_rejects_ipv4_mapped_private_ipv6(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://[::ffff:192.168.1.10]/admin")

    def test_rejects_non_global_benchmark_network(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://198.18.0.1/admin")

    def test_rejects_deprecated_ipv6_site_local_network(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://[fec0::1]/admin")

    def test_rejects_empty_url(self):
        with pytest.raises(URLValidationError, match="empty"):
            validate_crawl_url("")

    def test_rejects_whitespace_only_url(self):
        with pytest.raises(URLValidationError, match="empty"):
            validate_crawl_url("   ")

    def test_rejects_url_without_protocol(self):
        with pytest.raises(URLValidationError, match="must start with"):
            validate_crawl_url("example.com")

    def test_rejects_url_with_at_sign(self):
        with pytest.raises(URLValidationError, match="invalid characters"):
            validate_crawl_url("http://user:pass@example.com")

    def test_accepts_at_sign_in_query_value(self):
        assert validate_crawl_url("https://example.com/search?q=user@example.com") is True

    def test_rejects_url_with_backslash(self):
        with pytest.raises(URLValidationError, match="invalid characters"):
            validate_crawl_url("http://example.com\\@evil.com")

    def test_accepts_public_ip(self):
        assert validate_crawl_url("http://8.8.8.8") is True

    def test_accepts_public_ip_https(self):
        assert validate_crawl_url("https://1.1.1.1") is True

    def test_rejects_port_out_of_range_as_validation_error(self):
        with pytest.raises(URLValidationError, match="port"):
            validate_crawl_url("https://example.com:99999")

    def test_rejects_zero_port(self):
        with pytest.raises(URLValidationError, match="port"):
            validate_crawl_url("https://example.com:0")

    def test_rejects_malformed_ipv6_as_validation_error(self):
        with pytest.raises(URLValidationError, match="invalid"):
            validate_crawl_url("http://[::1")

    def test_rejects_embedded_control_characters(self):
        with pytest.raises(URLValidationError, match="control"):
            validate_crawl_url("https://exa\nmple.com")

    def test_rejects_excessively_long_url(self):
        with pytest.raises(URLValidationError, match="too long"):
            validate_crawl_url("https://example.com/" + "a" * 9000)


@pytest.mark.asyncio
async def test_admission_rejects_hostname_resolving_to_private_address():
    async def private_resolver(_hostname, _port):
        return ["10.0.0.5"]

    admission = CrawlTargetAdmission(resolver=private_resolver)

    with pytest.raises(URLValidationError, match="private"):
        await admission.admit("https://public-looking.example")


@pytest.mark.asyncio
async def test_admission_wraps_dns_timeout_as_validation_error():
    async def timeout_resolver(_hostname, _port):
        raise TimeoutError("dns timed out")

    admission = CrawlTargetAdmission(resolver=timeout_resolver)

    with pytest.raises(URLValidationError, match="cannot be resolved"):
        await admission.admit("https://slow-dns.example")


# ── allow_fake_ip 参数测试 (mihomo/Clash fake-IP 198.18.0.0/15 SSRF 豁免) ──


class TestValidateCrawlUrlWithFakeIp:
    """allow_fake_ip 标志的控制测试。"""

    def test_rejects_fake_ip_by_default(self):
        """默认 (allow_fake_ip=False) 仍阻止 198.18.0.0/15。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://198.18.0.1/admin")

    def test_accepts_fake_ip_when_flag_enabled(self):
        """字面 IP 不再豁免：allow_fake_ip=True 也拒绝 198.18.0.0/15 字面地址。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://198.18.2.102/torrents", allow_fake_ip=True)

    def test_accepts_198_19_x_when_flag_enabled(self):
        """198.19.x 属于 /15 范围，字面地址同样拒绝。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://198.19.255.255/test", allow_fake_ip=True)

    def test_still_rejects_192_168_with_fake_ip_flag(self):
        """allow_fake_ip=True 不应绕过 RFC 1918 私有地址。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://192.168.1.100:8080", allow_fake_ip=True)

    def test_still_rejects_10_x_with_fake_ip_flag(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://10.0.0.1", allow_fake_ip=True)

    def test_still_rejects_localhost_with_fake_ip_flag(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://localhost:8080", allow_fake_ip=True)

    def test_still_rejects_127_0_0_1_with_fake_ip_flag(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://127.0.0.1:8080", allow_fake_ip=True)

    def test_still_rejects_169_254_with_fake_ip_flag(self):
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://169.254.1.1", allow_fake_ip=True)

    def test_still_rejects_ipv4_mapped_private_with_fake_ip_flag(self):
        """IPv4-mapped IPv6 私有地址标志不受影响。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://[::ffff:192.168.1.10]/admin", allow_fake_ip=True)

    def test_still_rejects_ipv4_mapped_fake_ip_without_flag(self):
        """默认阻止 IPv4-mapped fake-IP。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://[::ffff:198.18.2.102]/admin")

    def test_accepts_ipv4_mapped_fake_ip_with_flag(self):
        """IPv4-mapped fake-IP 也是字面地址，allow_fake_ip=True 时同样拒绝。"""
        with pytest.raises(URLValidationError, match="private"):
            validate_crawl_url("http://[::ffff:198.18.2.102]/admin", allow_fake_ip=True)


@pytest.mark.asyncio
class TestCrawlTargetAdmissionWithFakeIp:
    """CrawlTargetAdmission 的 allow_fake_ip 集成测试。"""

    async def test_default_admission_rejects_fake_ip_resolver(self):
        """默认 (allow_fake_ip=False) 拒绝 DNS 解析到 198.18.x.x。"""

        async def fake_resolver(_hostname, _port):
            return ["198.18.2.102"]

        admission = CrawlTargetAdmission(resolver=fake_resolver)
        with pytest.raises(URLValidationError, match="private"):
            await admission.admit("https://xxxclub.to/torrents/search")

    async def test_admission_with_flag_allows_fake_ip_resolver(self):
        """allow_fake_ip=True 放行 DNS 解析到 198.18.x.x。"""

        async def fake_resolver(_hostname, _port):
            return ["198.18.2.102"]

        admission = CrawlTargetAdmission(resolver=fake_resolver, allow_fake_ip=True)
        result = await admission.admit("https://xxxclub.to/torrents/search")
        assert result == "https://xxxclub.to/torrents/search"

    async def test_admission_with_flag_allows_mixed_resolver(self):
        """Cloudflare 真实 IP + fake-IP 混合仍应放行。"""

        async def fake_resolver(_hostname, _port):
            return ["104.21.11.183", "198.18.2.102"]

        admission = CrawlTargetAdmission(resolver=fake_resolver, allow_fake_ip=True)
        result = await admission.admit("https://xxxclub.to/torrents/search")
        assert result == "https://xxxclub.to/torrents/search"

    async def test_admission_with_flag_still_rejects_private_resolver(self):
        """allow_fake_ip=True 不放行 RFC 1918 私有地址。"""

        async def fake_resolver(_hostname, _port):
            return ["192.168.1.1"]

        admission = CrawlTargetAdmission(resolver=fake_resolver, allow_fake_ip=True)
        with pytest.raises(URLValidationError, match="private"):
            await admission.admit("https://internal.example")


class TestDNSRebindingPeerGuard:
    def test_validate_httpx_response_peer_blocks_private_ip(self):
        from types import SimpleNamespace
        from magnet_harvester.utils.url_validator import validate_httpx_response_peer

        admission = CrawlTargetAdmission(allow_fake_ip=False)
        bad_stream = SimpleNamespace(
            get_extra_info=lambda k: ("127.0.0.1", 80) if k == "server_addr" else None
        )
        bad_resp = SimpleNamespace(extensions={"network_stream": bad_stream})
        with pytest.raises(URLValidationError, match="private"):
            validate_httpx_response_peer(bad_resp, admission, using_proxy=False)

        # Egress proxy connects to proxy host; skip direct peer check
        validate_httpx_response_peer(bad_resp, admission, using_proxy=True)

        good_stream = SimpleNamespace(
            get_extra_info=lambda k: ("93.184.216.34", 443) if k == "server_addr" else None
        )
        good_resp = SimpleNamespace(extensions={"network_stream": good_stream})
        validate_httpx_response_peer(good_resp, admission, using_proxy=False)

    async def test_page_fetcher_blocks_curl_cffi_private_primary_ip(self):
        from contextlib import asynccontextmanager
        from magnet_harvester.config import CrawlerConfig
        from magnet_harvester.page_fetch import PageFetcher

        admission = CrawlTargetAdmission(allow_fake_ip=False)
        body_read = []

        class FakeStreamResp:
            status_code = 200
            url = "https://rebind.example/page"
            headers = {"content-type": "text/html"}
            primary_ip = "127.0.0.1"
            encoding = "utf-8"

            async def aiter_content(self):
                body_read.append(True)
                yield b"<html>secret</html>"

        class FakeSession:
            @asynccontextmanager
            async def stream(self, *_args, **_kwargs):
                yield FakeStreamResp()

        cfg = CrawlerConfig(timeout=5, egress_proxy="")
        fetcher = PageFetcher(config=cfg, target_admission=admission)
        with pytest.raises(URLValidationError, match="private"):
            await fetcher._perform_http_request(FakeSession(), "https://rebind.example/page")
        assert body_read == [], "body must not be read when primary_ip is private"

        # With egress_proxy set, direct peer IP check is bypassed (peer is proxy)
        cfg_proxy = CrawlerConfig(timeout=5, egress_proxy="http://127.0.0.1:7890")
        fetcher_proxy = PageFetcher(config=cfg_proxy, target_admission=admission)
        resp = await fetcher_proxy._perform_http_request(
            FakeSession(), "https://rebind.example/page"
        )
        assert resp.status == 200

    async def test_db_invalidate_and_close_discards_tracked_connection(self):
        import tempfile
        from pathlib import Path
        from magnet_harvester.db import SQLiteDatabase

        with tempfile.TemporaryDirectory() as d:
            db = SQLiteDatabase(Path(d) / "t.db")
            try:
                async with db.read_tx() as conn:
                    await conn.exec_driver_sql("SELECT 1")
                assert len(db._live_aiosqlite_conns) == 1
                engine = db.get_async_engine()
                async with engine.connect() as sa_conn:
                    raw = await sa_conn.get_raw_connection()
                    engine.sync_engine.pool.dispatch.invalidate(
                        raw.dbapi_connection, None, RuntimeError("disconnect")
                    )
                assert len(db._live_aiosqlite_conns) == 0
            finally:
                await db.dispose()

    async def test_db_handle_error_fires_on_disconnect_sql_error(self):
        import tempfile
        from pathlib import Path
        from sqlalchemy import event, text
        from magnet_harvester.db import SQLiteDatabase

        with tempfile.TemporaryDirectory() as d:
            db = SQLiteDatabase(Path(d) / "t.db")
            try:
                async with db.read_tx() as conn:
                    await conn.exec_driver_sql("SELECT 1")
                assert len(db._live_aiosqlite_conns) == 1
                engine = db.get_async_engine()

                # Register marking listener before db's listener via insert=True so
                # db's _on_handle_error observes ctx.is_disconnect == True end-to-end.
                def _mark_disconnect(ctx):
                    ctx.is_disconnect = True

                event.listen(engine.sync_engine, "handle_error", _mark_disconnect, insert=True)

                with pytest.raises(Exception):
                    async with engine.connect() as sa_conn:
                        await sa_conn.execute(text("SELECT * FROM nonexistent_table_for_test"))
                assert len(db._live_aiosqlite_conns) == 0
            finally:
                await db.dispose()
