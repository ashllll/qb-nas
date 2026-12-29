"""授权模型（N23）：局域网信任 + 程序 API Key + 跨源/Host 防护 + 失败限流。

判定顺序：
1. **Host 是否可接受**（防 DNS rebinding，读和写与 OPTIONS 预检均受控）。
2. **浏览器发起的跨源写/WS 必须同源**（CORS_ALLOWED_ORIGINS 优先于 Sec-Fetch-Site；
   三元组 (scheme, host, port) 严格比对并自动归一 ws→http / wss→https）。
3. **模式**：trusted（默认局域网免 key）/ strict（写与 WS 必须 key，无 key 时 fail-closed）；
   strict 错误密钥尝试受 `limits` 滑动窗口限流保护防暴力爆破。
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, status
from limits import RateLimitItem, RateLimitItemPerMinute

from magnet_harvester.config import read_secret, settings

TRUSTED = "trusted"
STRICT = "strict"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_WS_SCHEME_TO_HTTP = {"ws": "http", "wss": "https"}
# RFC 1123 单标签主机名（禁止斜杠、空白、控制字符，且排除纯数字十进制 IP）
_RFC1123_SINGLE_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class _BoundedMovingWindowLimiter:
    """有界同步滑动窗口限流器（零后台线程、过期空键即刻回收、兼容 limits RateLimitItem 接口）。"""

    def __init__(self, max_keys: int = 4096) -> None:
        self._max_keys = max(64, int(max_keys))
        self._lock = threading.Lock()
        self._events: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune_key_locked(self, bucket_key: str, cutoff: float) -> deque[float] | None:
        dq = self._events.get(bucket_key)
        if dq is None:
            return None
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._events.pop(bucket_key, None)
            return None
        return dq

    @staticmethod
    def _compose_key(
        item: RateLimitItem, identifiers: tuple[object, ...]
    ) -> tuple[str, int, float]:
        amount = max(1, int(item.amount))
        window_sec = max(0.001, float(item.get_expiry()))
        key = item.key_for(*identifiers)
        return key, amount, window_sec

    def test(self, item: RateLimitItem, *identifiers: object) -> bool:
        bucket_key, amount, window_sec = self._compose_key(item, identifiers)
        cutoff = time.monotonic() - window_sec
        with self._lock:
            dq = self._prune_key_locked(bucket_key, cutoff)
            return dq is None or len(dq) < amount

    def hit(self, item: RateLimitItem, *identifiers: object) -> bool:
        bucket_key, amount, window_sec = self._compose_key(item, identifiers)
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            dq = self._prune_key_locked(bucket_key, cutoff)
            if dq is not None and len(dq) >= amount:
                self._events.move_to_end(bucket_key)
                return False
            if dq is None:
                while len(self._events) >= self._max_keys:
                    oldest_key, oldest_dq = next(iter(self._events.items()))
                    while oldest_dq and oldest_dq[0] <= cutoff:
                        oldest_dq.popleft()
                    self._events.pop(oldest_key, None)
                dq = deque()
                self._events[bucket_key] = dq
            else:
                self._events.move_to_end(bucket_key)
            dq.append(now)
            return True

    @property
    def tracked_key_count(self) -> int:
        with self._lock:
            return len(self._events)


# 错误密钥防暴力爆破限流（仅对认证失败计数，正常局域网请求永不触发；每来源每分钟 60 次）
_AUTH_FAIL_LIMIT = RateLimitItemPerMinute(60)
_auth_fail_limiter = _BoundedMovingWindowLimiter(max_keys=4096)


def reset_auth_rate_limiter() -> None:
    """测试辅助：清空内存中的认证失败限流窗口。"""
    global _auth_fail_limiter
    _auth_fail_limiter = _BoundedMovingWindowLimiter(max_keys=4096)


def auth_mode_of(value: object) -> str:
    """``AUTH_MODE`` 的唯一解释：只认 strict，其余一律 trusted（默认）。"""
    return STRICT if str(value or "").strip().lower() == STRICT else TRUSTED


def current_auth_mode() -> str:
    return auth_mode_of(getattr(settings, "AUTH_MODE", TRUSTED))


@dataclass(frozen=True)
class AuthContext:
    """一次请求的授权结论；``/api/auth`` 与写接口共用这一份。"""

    mode: str
    trusted: bool
    write: bool
    required: bool
    key_state: str  # not_required / missing / valid / invalid
    reason: str  # trusted_lan / strict_mode / no_key_configured / untrusted_host / cross_origin
    host_ok: bool
    origin_ok: bool
    ws_allowed: bool = True
    ws_requires_key: bool = False

    def as_auth_payload(self) -> dict[str, object]:
        """``GET /api/auth`` 的公开字段：只回答状态，绝不回声任何凭据。"""
        if not self.ws_allowed:
            ws_mode = "closed"
        elif self.ws_requires_key:
            ws_mode = "first-message"
        else:
            ws_mode = "open"
        return {
            "mode": self.mode,
            "trusted": self.trusted,
            "write": self.write,
            "required": self.required,
            "key": self.key_state,
            "reason": self.reason,
            "scheme": "X-API-Key" if self.required else None,
            "websocket": ws_mode,
        }


# ── Host ────────────────────────────────────────────────────────────────


def _parse_host_authority(host_header: str | None) -> tuple[str, int | None] | None:
    """基于标准库 urlsplit(f"//{raw}") 严格解析 Host 头，杜绝 [::1]garbage 等畸形绕过。"""
    raw = (host_header or "").strip()
    if not raw:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    if "/" in raw or "?" in raw or "#" in raw or "@" in raw or "\\" in raw:
        return None
    try:
        parts = urlsplit(f"//{raw}")
        port = parts.port  # 触发非法端口 / [::1]garbage 的 ValueError
    except ValueError:
        return None
    if parts.path or parts.query or parts.fragment or parts.username is not None:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    host = (parts.hostname or "").strip().lower()
    if not host:
        return None
    return host, port


def hostname_of(host_header: str | None) -> str:
    """从 Host 头取出小写主机名（去端口、去 IPv6 方括号）；畸形头返回空串。"""
    parsed = _parse_host_authority(host_header)
    return parsed[0] if parsed is not None else ""


@lru_cache(maxsize=16)
def _parse_trusted_hosts(raw: str) -> frozenset[str]:
    out: set[str] = set()
    for item in raw.split(","):
        host = hostname_of(item.strip())
        if host:
            out.add(host.rstrip("."))
    return frozenset(out)


def _configured_trusted_hosts() -> frozenset[str]:
    return _parse_trusted_hosts(str(getattr(settings, "TRUSTED_HOSTS", "") or ""))


def _is_local_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return _is_local_ip(mapped)
    return addr.is_loopback or addr.is_private or addr.is_link_local or addr.is_unspecified


def _is_local_hostname(host: str) -> bool:
    if not host:
        return False
    normalized = host.rstrip(".")
    if not normalized:
        return False
    if normalized in {"localhost", "0.0.0.0", "::", "::1"}:
        return True
    if normalized.endswith(".localhost") or normalized.endswith(".local"):
        return True
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        # 单标签局域网主机名：严格符合 RFC 1123 且排除纯数字十进制 IP（如 2130706433）
        if "." in normalized or normalized.isdigit():
            return False
        return bool(_RFC1123_SINGLE_LABEL_RE.fullmatch(normalized))
    return _is_local_ip(address)


def host_allowed(host_header: str | None) -> bool:
    """Host 头是否属于「本机/局域网」或显式允许的域名。"""
    host = hostname_of(host_header)
    if not host:
        return False
    if host.rstrip(".") in _configured_trusted_hosts():
        return True
    return _is_local_hostname(host)


# ── Origin / Sec-Fetch-Site ─────────────────────────────────────────────


def _normalize_scheme(scheme: str | None) -> str:
    lowered = (scheme or "http").strip().lower()
    return _WS_SCHEME_TO_HTTP.get(lowered, lowered)


def _authority(value: str, *, default_scheme: str | None = None) -> tuple[str, str, int] | None:
    """把 Origin / Host 归一成 (scheme, hostname, port) 三元组；畸形输入返回 None 绝不抛 500。"""
    text = (value or "").strip()
    if not text or text.lower() == "null":
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    if "://" in text:
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return None
        if parts.username is not None or parts.password is not None:
            return None
        scheme = _normalize_scheme(parts.scheme)
        if scheme not in {"http", "https"}:
            return None
        host = (parts.hostname or "").strip().lower().rstrip(".")
        if not host:
            return None
        effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
        return scheme, host, int(effective_port)

    if default_scheme is None:
        return None
    parsed = _parse_host_authority(text)
    if parsed is None:
        return None
    host, port = parsed
    scheme = _normalize_scheme(default_scheme)
    if scheme not in {"http", "https"}:
        return None
    effective_port = port if port is not None else _DEFAULT_PORTS[scheme]
    return scheme, host.rstrip("."), int(effective_port)


@lru_cache(maxsize=16)
def _parse_configured_origins(raw: str) -> frozenset[str]:
    return frozenset(item.strip().rstrip("/").lower() for item in raw.split(",") if item.strip())


def _configured_origins() -> frozenset[str]:
    return _parse_configured_origins(str(getattr(settings, "CORS_ALLOWED_ORIGINS", "") or ""))


def origin_allowed(headers, scheme: str = "http") -> bool:
    """浏览器发起的跨源写/WS 一律拒绝；没有 Origin 的程序请求放行。

    检查顺序：
    1. 若显式配置了 CORS_ALLOWED_ORIGINS 白名单且 Origin 命中，直接放行（优先于 Sec-Fetch-Site）。
    2. Sec-Fetch-Site 非 same-origin / none 一律拦截。
    3. 无 Origin 的程序客户端放行。
    4. Origin 与 Host 做 (scheme, hostname, port) 三元组严格比对（ws→http / wss→https 归一）。
    """
    origin = (headers.get("origin") or "").strip()
    fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()

    if origin:
        normalized = origin.rstrip("/").lower()
        if normalized in _configured_origins():
            return True

    if fetch_site and fetch_site not in {"same-origin", "none"}:
        return False

    if not origin:
        return True

    request_scheme = _normalize_scheme(scheme)
    request_host = (headers.get("host") or "").strip()
    origin_authority = _authority(origin, default_scheme=None)
    request_authority = _authority(request_host, default_scheme=request_scheme)
    return bool(origin_authority and request_authority and origin_authority == request_authority)


# ── 判定 ────────────────────────────────────────────────────────────────


def expected_api_key(request: Request) -> str:
    """统一读取当前部署生效的 API Key（REST 与 WS 共用，安全解包 SecretStr）。"""
    ctx = getattr(request.app.state, "ctx", None)
    runtime = getattr(ctx, "runtime", None)
    value = getattr(runtime, "api_key", None)
    if value is None:
        value = getattr(settings, "API_KEY", "")
    return read_secret(value).strip()


def _safe_compare(supplied: str, expected: str) -> bool:
    """UTF-8 字节常量时间比较；绝不因非 ASCII 字符抛 TypeError（且按 HTTP 头规范拒收非 ASCII 密钥）。"""
    if not supplied.isascii() or not expected.isascii():
        return False
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def resolve_auth(request: Request) -> AuthContext:
    """计算一份请求的授权结论；``/api/auth``、写依赖和 WS 都调它。"""
    mode = current_auth_mode()
    host_ok = host_allowed(request.headers.get("host"))
    origin_ok = origin_allowed(request.headers, request.url.scheme)

    expected = expected_api_key(request)
    supplied = (request.headers.get("x-api-key") or "").strip()

    if not expected:
        key_state = "not_required"
    elif not supplied:
        key_state = "missing"
    elif _safe_compare(supplied, expected):
        key_state = "valid"
    else:
        key_state = "invalid"

    trusted = mode == TRUSTED and host_ok and origin_ok
    required = mode == STRICT and bool(expected)
    insecure_dev_write = not expected and bool(getattr(settings, "ALLOW_INSECURE_WRITE_API", False))
    write = host_ok and origin_ok and (trusted or key_state == "valid" or insecure_dev_write)
    ws_requires_key = required
    ws_allowed = host_ok and origin_ok and (mode == TRUSTED or bool(expected) or insecure_dev_write)

    if not host_ok:
        reason = "untrusted_host"
    elif not origin_ok:
        reason = "cross_origin"
    elif mode == TRUSTED:
        reason = "trusted_lan"
    elif not expected:
        reason = "no_key_configured"
    else:
        reason = "strict_mode"

    return AuthContext(
        mode=mode,
        trusted=trusted,
        write=write,
        required=required,
        key_state="not_required" if mode == TRUSTED or not expected else key_state,
        reason=reason,
        host_ok=host_ok,
        origin_ok=origin_ok,
        ws_allowed=ws_allowed,
        ws_requires_key=ws_requires_key,
    )


def host_block_payload() -> dict[str, str]:
    return {
        "detail": "这个地址不在 NAS 允许访问的主机名列表里",
        "code": "untrusted_host",
        "hint": "用 NAS 的局域网 IP（如 http://192.168.20.193:8899）打开；"
        "如果是通过域名/反向代理访问，把这个域名加进 NAS config/.env 的 TRUSTED_HOSTS。",
    }


def cross_origin_payload() -> dict[str, str]:
    return {
        "detail": "跨源请求被拒绝",
        "code": "cross_origin_blocked",
        "hint": "写操作只能从 NAS 页面本身发起。程序调用请直接请求 API（不带浏览器 Origin）；"
        "若通过 HTTPS 反向代理访问，请在 config/.env 配置 TRUSTED_PROXY_IPS 或 CORS_ALLOWED_ORIGINS。",
    }


def _rate_limit_key(connection: object) -> str:
    client = getattr(connection, "client", None)
    host = getattr(client, "host", None) or "unknown"
    return f"auth_fail:{host}"


def is_auth_rate_limited(connection: object) -> bool:
    """无消耗检查来源 IP 是否已处于认证失败限流窗口内（防止爆破期命中正确密钥绕过 429）。"""
    return not bool(_auth_fail_limiter.test(_AUTH_FAIL_LIMIT, _rate_limit_key(connection)))


def check_auth_fail_rate_limit(connection: object) -> bool:
    """记录一次失败的认证尝试；返回 False 表示已触发每分钟上限（防暴力爆破）。"""
    return bool(_auth_fail_limiter.hit(_AUTH_FAIL_LIMIT, _rate_limit_key(connection)))


async def require_api_key(request: Request) -> None:
    """写接口（及受保护配置读接口）的授权依赖：Host/Origin 先过，再按模式决定要不要 key。"""
    ctx = getattr(request.app.state, "ctx", None)
    if ctx is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service initializing",
        )

    auth = resolve_auth(request)
    if not auth.host_ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=host_block_payload())
    if not auth.origin_ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=cross_origin_payload())
    if auth.required and not auth.trusted and is_auth_rate_limited(request):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "detail": "认证失败次数过多，请稍后重试",
                "code": "auth_rate_limited",
                "hint": "请检查客户端 X-API-Key 配置，1 分钟后自动解除限流。",
            },
        )
    if auth.write:
        return

    if auth.key_state == "not_required":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "detail": "严格模式没有配置 API_KEY，写接口已关闭",
                "code": "auth_not_configured",
                "hint": "AUTH_MODE=strict 时必须同时在 NAS config/.env 里配置 API_KEY；"
                "只有本地开发才可临时设 ALLOW_INSECURE_WRITE_API=true。",
            },
            headers={"WWW-Authenticate": "X-API-Key"},
        )

    # 仅对失败密钥尝试计数限流（limits 同步内存滑动窗口，线程安全且不绑定特定事件循环）
    if not check_auth_fail_rate_limit(request):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "detail": "认证失败次数过多，请稍后重试",
                "code": "auth_rate_limited",
                "hint": "请检查客户端 X-API-Key 配置，1 分钟后自动解除限流。",
            },
        )

    if auth.key_state == "missing":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "detail": "缺少 X-API-Key 请求头",
                "code": "api_key_missing",
                "hint": "这台设备当前只读。浏览器页面在局域网内不需要 key；"
                "程序调用请在 X-API-Key 头里带上 NAS config/.env 里的 API_KEY。",
            },
            headers={"WWW-Authenticate": "X-API-Key"},
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={
            "detail": "X-API-Key 不正确",
            "code": "api_key_invalid",
            "hint": "确认 key 与 NAS config/.env 里的 API_KEY 一致（重装/换机后最容易对不上）。",
        },
        headers={"WWW-Authenticate": "X-API-Key"},
    )
