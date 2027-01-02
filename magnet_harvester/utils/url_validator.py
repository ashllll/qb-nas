"""Crawl target admission and SSRF prevention."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

_HTTP_URL_ADAPTER: TypeAdapter[AnyHttpUrl] = TypeAdapter(AnyHttpUrl)


def sanitize_detail_url(raw: str | None) -> str | None:
    """用 Pydantic AnyHttpUrl 校验详情页链接仅允许 http/https，合法时原样返回 str。"""
    if raw is None:
        return None
    candidate = str(raw).strip()
    if not candidate:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        return None
    try:
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        _HTTP_URL_ADAPTER.validate_python(candidate)
    except (ValidationError, ValueError):
        return None
    return candidate


class URLValidationError(ValueError):
    """Raised when a URL fails Crawl target admission."""


Resolver = Callable[[str, int], Awaitable[list[str]]]

MAX_CRAWL_URL_LENGTH = 8192

# mihomo (Clash Meta) / Clash fake-IP 模式使用 198.18.0.0/15（RFC 2544 基准测试范围）
# 代理端本地 DNS 将域名解析为该网段地址，主机真实 IP（如 Cloudflare）为公网地址
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")

# SSRF 显式拦截网段：NAT64、IPv4-compatible/SIIT、CGNAT、6to4（含任播中继）、Teredo
_BLOCKED_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),  # RFC 6052 Well-Known NAT64
    ipaddress.ip_network("64:ff9b:1::/48"),  # RFC 8215 Local-Use NAT64
    ipaddress.ip_network("::/96"),  # RFC 4291 IPv4-compatible IPv6 (e.g. ::127.0.0.1)
    ipaddress.ip_network(
        "::ffff:0:0:0/96"
    ),  # RFC 2765 SIIT IPv4-translated IPv6 (::ffff:0:x.x.x.x)
    ipaddress.ip_network("100.64.0.0/10"),  # RFC 6598 CGNAT
    ipaddress.ip_network("192.88.99.0/24"),  # RFC 7526 6to4 relay anycast
    ipaddress.ip_network("2002::/16"),  # RFC 3056 6to4
    ipaddress.ip_network("2001::/32"),  # RFC 4380 Teredo
)


def _is_unsafe_address(value: str, allow_fake_ip: bool = False) -> bool:
    ip = ipaddress.ip_address(value)
    mapped_ipv4 = getattr(ip, "ipv4_mapped", None)
    if mapped_ipv4 is not None:
        return _is_unsafe_address(str(mapped_ipv4), allow_fake_ip=allow_fake_ip)
    sixtofour = getattr(ip, "sixtofour", None)
    if sixtofour is not None:
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None:
        return True
    if any(ip in net for net in _BLOCKED_NETWORKS):
        return True
    if allow_fake_ip and ip in FAKE_IP_NETWORK:
        return False
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    )


def _is_noncanonical_ipv4_literal(host: str) -> bool:
    """拦截十进制、十六进制、八进制及简写 IPv4（如 2130706433 / 0x7f000001 / 127.1 / 198.18.1）。"""
    try:
        ipaddress.IPv4Address(host)
        return False  # 标准点分四段，交给常规 IP 判定
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return False


_UNICODE_DOTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})


def _validate_hostname(hostname: str | None, allow_fake_ip: bool = False) -> None:
    if not hostname:
        raise URLValidationError("URL has no hostname")
    stripped = hostname.translate(_UNICODE_DOTS).rstrip(".")
    if not stripped:
        raise URLValidationError("URL has no hostname")
    if not stripped.isascii():
        try:
            stripped = stripped.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise URLValidationError("URL hostname is invalid IDNA") from exc
    normalized = stripped.rstrip(".").lower()
    if not normalized:
        raise URLValidationError("URL has no hostname")
    if normalized == "localhost" or normalized.endswith(".localhost"):
        raise URLValidationError("URL resolves to a private address")
    if _is_noncanonical_ipv4_literal(normalized):
        raise URLValidationError("URL uses non-canonical IPv4 literal")
    try:
        # 字面 IP 不做 fake-IP 豁免（fake-IP 只对域名解析生效，字面直连不走代理池）
        literal_flag = False
        ipaddress.ip_address(normalized)
    except ValueError:
        literal_flag = allow_fake_ip
    try:
        if _is_unsafe_address(normalized, allow_fake_ip=literal_flag):
            raise URLValidationError("URL resolves to a private address")
    except URLValidationError:
        raise
    except ValueError:
        pass


def _validate_protocol(parsed) -> None:
    if parsed.scheme not in ("http", "https"):
        if not parsed.scheme:
            raise URLValidationError("URL must start with http:// or https://")
        raise URLValidationError(f"Unsupported protocol: {parsed.scheme}")


def validate_crawl_url(url: str, allow_fake_ip: bool = False) -> bool:
    """Validate the literal URL shape before network resolution."""
    if not url or not url.strip():
        raise URLValidationError("URL is empty")
    candidate = url.strip()
    if len(candidate) > MAX_CRAWL_URL_LENGTH:
        raise URLValidationError("URL is too long")
    if any(ord(char) < 32 or ord(char) == 127 for char in candidate):
        raise URLValidationError("URL contains control characters")
    try:
        parsed = urlparse(candidate)
    except ValueError as exc:
        raise URLValidationError("URL is invalid") from exc
    _validate_protocol(parsed)
    try:
        port = parsed.port
    except ValueError as exc:
        raise URLValidationError("URL port is invalid") from exc
    if port is not None and port < 1:
        raise URLValidationError("URL port is invalid")
    if parsed.username is not None or parsed.password is not None or "\\" in parsed.netloc:
        raise URLValidationError("URL contains invalid characters (@ or \\)")
    _validate_hostname(parsed.hostname, allow_fake_ip=allow_fake_ip)
    return True


async def _resolve_host(hostname: str, port: int, timeout: float = 5.0) -> list[str]:
    loop = asyncio.get_running_loop()
    records = await asyncio.wait_for(
        loop.getaddrinfo(
            hostname,
            port,
            family=socket.AF_UNSPEC,
            type=socket.SOCK_STREAM,
        ),
        timeout=timeout,
    )
    return list({record[4][0] for record in records})


class CrawlTargetAdmission:
    """Admits initial and discovered Crawl targets."""

    def __init__(
        self,
        resolver: Resolver | None = None,
        allow_fake_ip: bool = False,
    ):
        self._resolver = resolver or _resolve_host
        self._allow_fake_ip = allow_fake_ip

    def validate_peer_ip(self, peer_ip: str) -> None:
        """Re-check the actual connected peer IP to defeat DNS-rebinding TOCTOU."""
        if not peer_ip or _is_unsafe_address(peer_ip, allow_fake_ip=self._allow_fake_ip):
            raise URLValidationError("URL resolves to a private address")

    async def admit_with_ips(self, url: str) -> tuple[str, list[str]]:
        """Validate URL and return both the normalized URL and resolved allowed IPs."""
        candidate = url.strip()
        validate_crawl_url(candidate, allow_fake_ip=self._allow_fake_ip)
        parsed = urlparse(candidate)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addresses = await self._resolver(parsed.hostname or "", port)
        except (OSError, UnicodeError, TimeoutError) as exc:
            raise URLValidationError(f"URL hostname cannot be resolved: {parsed.hostname}") from exc
        if not addresses:
            raise URLValidationError(f"URL hostname cannot be resolved: {parsed.hostname}")
        if any(
            _is_unsafe_address(address, allow_fake_ip=self._allow_fake_ip) for address in addresses
        ):
            raise URLValidationError("URL resolves to a private address")
        return candidate, addresses

    async def admit(self, url: str) -> str:
        candidate, _ = await self.admit_with_ips(url)
        return candidate


def validate_httpx_response_peer(
    response: object,
    admission: CrawlTargetAdmission,
    *,
    using_proxy: bool = False,
) -> None:
    """Validate the actual connected peer IP on an HTTP response to prevent DNS-rebinding TOCTOU."""
    if using_proxy:
        return
    extensions = getattr(response, "extensions", None)
    if not isinstance(extensions, dict):
        return
    stream = extensions.get("network_stream")
    if stream is None:
        return
    get_extra = getattr(stream, "get_extra_info", None)
    if not callable(get_extra):
        return
    server_addr = get_extra("server_addr")
    if isinstance(server_addr, (tuple, list)) and server_addr:
        peer_ip = str(server_addr[0] or "").strip()
        if peer_ip:
            admission.validate_peer_ip(peer_ip)
