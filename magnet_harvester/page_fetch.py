"""取页层：一次请求的可靠性与 SSRF 纵深防御全部收在这里。

设计顺序（按对用户的重要性）：

1. **快**：公开页先用 ``curl_cffi.requests.AsyncSession``（流式读取 + 5 MiB 硬上限）
   拿 HTML；只有确认需要 JS（Cloudflare/空壳页/403）才升级原生 Playwright。
2. **稳**：按站点限速 + 并发上限 + 单请求超时 + 指数退避；浏览器异常断连自动重建；
   失败落到枚举原因，下游能把「为什么没结果」原样说给用户。
3. **安**：HTTP 逐跳准入；浏览器按目标站点建独立短生命周期 ``BrowserContext``，
   以原生 ``context.route_web_socket`` 拦截 WebSocket、以 ``route.fetch(max_redirects=0)``
   逐跳准入 30x 重定向（严格区分主框架与 iframe、跨源剥离凭据、301/302/303 POST 降级 GET），
   ``_admitted_browser_origins`` 使用 ``cachetools.TTLCache`` 限时过期；
   生产推荐配合 ``CRAWLER_EGRESS_PROXY``（Stripe smokescreen）实现端到端出口闭环。

这一层不知道「磁力」是什么，只负责把 URL 变成 HTML（或一个明确的原因）。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

from aiolimiter import AsyncLimiter
from cachetools import LRUCache, TTLCache

from magnet_harvester.config import CrawlerConfig
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.url_validator import validate_crawl_url

log = logging.getLogger(__name__)

# 5 跳足够覆盖常见短链/登录跳转；再多属于异常站点。
_MAX_REDIRECTS = 5
_MAX_BROWSER_NAV_REDIRECTS = 8
_MAX_PAGE_BYTES = 5 * 1024 * 1024  # 5 MiB 硬上限，防止大文件/压缩炸弹引发 OOM
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_ANCHOR_TAG_RE = re.compile(r"<a\s", re.IGNORECASE)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_SENSITIVE_CROSS_ORIGIN_HEADERS = frozenset(
    {"authorization", "cookie", "proxy-authorization", "x-api-key"}
)
_BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_BINARY_CONTENT_TYPE_PREFIXES = (
    "video/",
    "audio/",
    "image/",
    "font/",
    "application/octet-stream",
    "application/zip",
    "application/gzip",
    "application/x-rar",
    "application/x-7z",
    "application/pdf",
    "application/x-bittorrent",
)
_DISABLE_SERVICE_WORKER_SCRIPT = """
(() => {
  try {
    Object.defineProperty(Navigator.prototype, "serviceWorker", {
      configurable: true,
      get: () => undefined,
    });
  } catch (error) {
    /* 个别浏览器不允许改写原型；禁用失败时保留页面可用的兜底。 */
  }
  try {
    Object.defineProperty(globalThis, "SharedWorker", {
      configurable: true,
      get: () => undefined,
    });
  } catch (error) {
    /* 禁用 SharedWorker 防 blob: SharedWorker 绕过 CDP 路由。 */
  }
  try {
    if (typeof window !== "undefined") {
      Object.defineProperty(window, "open", {
        configurable: true,
        get: () => (() => null),
      });
    }
  } catch (error) {
    /* 禁用 window.open 防弹窗绕过单页路由守卫。 */
  }
})();
"""


def _safe_decode(raw: bytes | bytearray, encoding: str | None) -> str:
    """安全解码字节流：遇到未知或恶意 charset 名称时捕获 LookupError 并回退 UTF-8。"""
    enc = (encoding or "").strip() or "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    return "timeout" in name or "timed out" in text


class _SSRFBlockedError(RuntimeError):
    """浏览器路由层拦截到不安全目标（SSRF / 危险协议 / 越权重定向）。"""


class _ResponseTooLargeError(ValueError):
    """响应体超过 _MAX_PAGE_BYTES 上限。"""


class _BinaryContentError(ValueError):
    """响应 Content-Type 为非文本大二进制资源。"""


class FailureReason(str, Enum):
    """失败原因枚举 — 与《约定》一致，p1 直接透传给 Web UI。"""

    NO_MAGNET = "no_magnet"
    BLOCKED = "blocked"
    TIMEOUT = "timeout"
    HTTP_ERROR = "http_error"
    PARSE_ERROR = "parse_error"
    UNSAFE_URL = "unsafe_url"
    BROWSER_UNAVAILABLE = "browser_unavailable"


#: 命中任一标记就认为「HTTP 拿到的是人机校验页，不是内容」。
CHALLENGE_MARKERS = (
    "just a moment",
    "cf-challenge",
    "challenge-platform",
    "attention required",
    "ddos protection",
    "enable javascript and cookies",
    "verify you are human",
    "checking your browser",
    "cf_chl_opt",
)


@dataclass
class PageFetch:
    """一次取页的结果。``reason`` 为空才算成功。"""

    url: str
    status: int = 0
    html: str = ""
    via: str = "http"
    elapsed_ms: int = 0
    reason: FailureReason | None = None
    message: str = ""
    detail_links: int = 0
    is_root: bool = False

    @property
    def ok(self) -> bool:
        return self.reason is None

    def as_event(self) -> dict[str, Any]:
        return {
            "kind": "page",
            "url": self.url,
            "status": self.status,
            "html": self.html,
            "via": self.via,
            "elapsed_ms": self.elapsed_ms,
            "reason": self.reason.value if self.reason else None,
            "message": self.message,
            "success": self.ok,
            "detail_links": self.detail_links,
            "is_root": self.is_root,
        }


def _parse_retry_after(value: str, *, cap: float = 10.0) -> float | None:
    """解析 HTTP Retry-After 头（支持秒数与 HTTP-date），上限 cap 秒避免长时间卡死。"""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return max(0.0, min(seconds, cap))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            delay = dt.timestamp() - time.time()
            return max(0.0, min(delay, cap))
    except (TypeError, ValueError, OverflowError):
        pass
    return None


class HostRateLimiter:
    """每个站点一条最小间隔通道（内部委派成熟库 aiolimiter.AsyncLimiter + LRUCache 封顶）。"""

    def __init__(self, min_interval: float, *, max_hosts: int = 512) -> None:
        self._min_interval = max(0.0, float(min_interval))
        self._limiters: LRUCache[str, AsyncLimiter] = LRUCache(maxsize=max_hosts)
        self._loop: asyncio.AbstractEventLoop | None = None

    async def wait(self, host: str) -> float:
        if self._min_interval <= 0:
            return 0.0
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._limiters.clear()
            self._loop = loop
        limiter = self._limiters.get(host)
        if limiter is None:
            limiter = AsyncLimiter(1, self._min_interval)
            self._limiters[host] = limiter
        started = time.monotonic()
        await limiter.acquire()
        return max(0.0, time.monotonic() - started)


def _looks_like_challenge(html: str) -> bool:
    lowered = (html or "")[:20000].lower()
    return any(marker in lowered for marker in CHALLENGE_MARKERS)


def _looks_like_empty_shell(html: str) -> bool:
    """页面 HTTP 200，但正文几乎是空的、只有脚本 —— 典型 SPA/JS 门（零 5 MiB 全页 lower 拷贝）。"""
    if not html:
        return True
    if _ANCHOR_TAG_RE.search(html):
        return False
    idx = html.lower().find("<body") if len(html) < 4096 else -1
    if len(html) >= 4096:
        body_m = re.search(r"<body", html, re.IGNORECASE)
        body_len = len(html) - body_m.end() if body_m else len(html)
    else:
        body_len = len(html) - idx - 5 if idx >= 0 else len(html)
    return body_len < 400 and bool(_SCRIPT_TAG_RE.search(html))


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or (443 if scheme in {"https", "wss"} else 80)
    except ValueError:
        port = 0
    return (scheme, host, port)


def _prepare_redirect_request(
    status: int,
    method: str,
    headers: dict[str, str],
    post_data: Any,
    prev_url: str,
    next_url: str,
) -> tuple[str, dict[str, str], Any]:
    """根据 HTTP 重定向规范构造下一跳请求：301/302/303 POST 降级 GET，跨源剥离凭据，并移除 Host 与 HTTP/2 伪头。"""
    next_method = (method or "GET").upper()
    cleaned_headers = {
        k: v
        for k, v in (headers or {}).items()
        if not str(k).startswith(":") and str(k).lower() != "host"
    }
    next_body = post_data

    if (status == 303 and next_method not in {"GET", "HEAD"}) or (
        status in {301, 302} and next_method == "POST"
    ):
        next_method = "GET"
        next_body = None
        for key in list(cleaned_headers):
            if key.lower() in {"content-length", "content-type"}:
                cleaned_headers.pop(key, None)

    if _origin_tuple(prev_url) != _origin_tuple(next_url):
        for key in list(cleaned_headers):
            if key.lower() in _SENSITIVE_CROSS_ORIGIN_HEADERS:
                cleaned_headers.pop(key, None)

    return next_method, cleaned_headers, next_body


def _strip_location_headers(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in (headers or {}).items() if k.lower() != "location"}


def _header_get(headers: Any, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    try:
        value = headers.get(name) or headers.get(target) or headers.get(name.title())
    except AttributeError:  # pragma: no cover
        return ""
    if value is None and hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == target:
                value = v
                break
    if isinstance(value, bytes):
        return value.decode("latin-1", "replace")
    return str(value or "")


def _redirect_location(response: Any) -> str:
    return _header_get(getattr(response, "headers", None), "location")


def _is_binary_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return False
    return any(ct.startswith(prefix) for prefix in _BINARY_CONTENT_TYPE_PREFIXES)


def _content_length_exceeds(headers: Any, max_bytes: int = _MAX_PAGE_BYTES) -> bool:
    raw = _header_get(headers, "content-length").strip()
    if not raw or not raw.isdigit():
        return False
    return int(raw) > max_bytes


def _cookies_for_host(cookies: list[dict], target_url: str) -> list[dict]:
    """仅筛选匹配当前目标主机的 Cookie，避免把 A 站登录态注入 B 站上下文。"""
    if not cookies:
        return []
    parsed = urlparse(target_url)
    host = (parsed.hostname or "").lower()
    if not host:
        return []
    is_https = (parsed.scheme or "").lower() == "https"
    matched: list[dict] = []
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            item = dict(cookie)
            if is_https:
                item.setdefault("secure", True)
            item.setdefault("sameSite", "Lax")
            matched.append(item)
    return matched


def _http_cookie_header(cookies: list[dict], target_url: str) -> str:
    """为 HTTP-first 单跳构造按目标主机隔离的 Cookie 请求头，防止跨站泄露或明文发送 Secure Cookie。"""
    matched = _cookies_for_host(cookies, target_url)
    if not matched:
        return ""
    scheme = (urlparse(target_url).scheme or "http").lower()
    pairs: list[str] = []
    for cookie in matched:
        if scheme != "https" and bool(cookie.get("secure")):
            continue
        name = str(cookie.get("name") or "").strip()
        if not name:
            continue
        value = str(cookie.get("value") or "")
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


@dataclass
class _SimpleHttpResponse:
    status: int
    html_content: str
    url: str
    headers: dict[str, str]


class _PlaywrightBrowserSession:
    """基于原生 ``playwright.async_api`` 的长期单 Browser + 按站隔离 BrowserContext 会话。"""

    def __init__(
        self,
        config: CrawlerConfig,
        *,
        cookies: list[dict] | None = None,
        egress_proxy: str = "",
        target_admission: Any | None = None,
        guard_context_setup: Callable[[Any, Any, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._cookies = cookies or []
        self._egress_proxy = egress_proxy.strip()
        self._target_admission = target_admission
        self._guard_context_setup = guard_context_setup
        self._playwright: Any = None
        self._browser: Any = None

    def is_connected(self) -> bool:
        return bool(self._browser is not None and self._browser.is_connected())

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(headless=self._config.headless)
        except BaseException:
            try:
                await asyncio.shield(self.close())
            except BaseException:
                pass
            raise

    async def close(self) -> None:
        browser, self._browser = self._browser, None
        pw, self._playwright = self._playwright, None
        if browser is not None:
            try:
                await browser.close()
            except Exception as exc:  # pragma: no cover
                log.debug("关闭 Playwright Browser 失败: %s", exc)
        if pw is not None:
            try:
                await pw.stop()
            except Exception as exc:  # pragma: no cover
                log.debug("停止 Playwright 驱动失败: %s", exc)

    async def fetch(
        self,
        url: str,
        *,
        timeout: int,
        network_idle: bool = False,
        wait: int = 0,
        disable_resources: bool = True,
        page_action: Callable[[Any], Awaitable[Any]] | None = None,
        page_setup: Callable[[Any], Awaitable[None]] | None = None,
    ) -> _SimpleHttpResponse:
        if self._browser is None or not self._browser.is_connected():
            raise RuntimeError("Playwright browser is not connected")

        context_kwargs: dict[str, Any] = {}
        if self._egress_proxy:
            context_kwargs["proxy"] = {"server": self._egress_proxy}

        context = await self._browser.new_context(**context_kwargs)
        try:
            # 每个独立短生命周期 Context 只注册一次 init_script（杜绝 N 次累积泄漏）。
            await context.add_init_script(_DISABLE_SERVICE_WORKER_SCRIPT)
            scoped_cookies = _cookies_for_host(self._cookies, url)
            if scoped_cookies:
                await context.add_cookies(scoped_cookies)

            page = await context.new_page()
            nav_state: dict[str, Any] = {
                "in_outer_goto": False,
                "pending_redirect": None,
                "ssrf_error": None,
                "disable_resources": disable_resources,
            }
            if self._guard_context_setup is not None:
                await self._guard_context_setup(context, page, nav_state)
            elif page_setup is not None:
                await page_setup(page)

            wait_until = "networkidle" if network_idle else "load"
            current_url = url
            referer: str | None = None
            response: Any = None

            for hop in range(_MAX_BROWSER_NAV_REDIRECTS + 1):
                nav_state["pending_redirect"] = None
                nav_state["ssrf_error"] = None
                nav_state["in_outer_goto"] = True
                try:
                    goto_kwargs: dict[str, Any] = {"timeout": timeout, "wait_until": wait_until}
                    if referer:
                        goto_kwargs["referer"] = referer
                    response = await page.goto(current_url, **goto_kwargs)
                except Exception as exc:
                    nav_state["in_outer_goto"] = False
                    if nav_state["ssrf_error"] is not None:
                        raise _SSRFBlockedError(str(nav_state["ssrf_error"])) from exc
                    pending = nav_state["pending_redirect"]
                    if pending is not None and "ERR_ABORTED" in str(exc):
                        if hop >= _MAX_BROWSER_NAV_REDIRECTS:
                            raise RuntimeError(
                                f"浏览器重定向次数超过上限: {_MAX_BROWSER_NAV_REDIRECTS}"
                            ) from exc
                        next_url, prev_url = pending
                        current_url = next_url
                        referer = prev_url
                        continue
                    raise
                else:
                    nav_state["in_outer_goto"] = False
                    if nav_state["ssrf_error"] is not None:
                        raise _SSRFBlockedError(str(nav_state["ssrf_error"]))
                    break

            if wait > 0:
                await page.wait_for_timeout(wait)
            extra_html = ""
            if page_action is not None:
                action_result = await page_action(page)
                if isinstance(action_result, str) and action_result:
                    extra_html = action_result

            html = await page.content()
            if extra_html:
                html = f"{html}\n{extra_html}"
            status = int(response.status) if response is not None else 200
            headers = dict(response.headers) if response is not None else {}
            final_url = str(page.url or current_url)
            return _SimpleHttpResponse(
                status=status,
                html_content=html,
                url=final_url,
                headers=headers,
            )
        finally:
            await context.close()


class PageFetcher:
    """HTTP 优先、按需升级浏览器的取页器（会话长期复用）。

    依赖注入点：``http_factory`` / ``browser_factory`` 让测试完全离线。
    """

    def __init__(
        self,
        config: CrawlerConfig,
        *,
        http_factory: Callable[[], Any] | None = None,
        browser_factory: Callable[[], Any] | None = None,
        target_admission: Any | None = None,
        page_preparer: Any | None = None,
        cookies: list[dict] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._config = config
        self._http_factory = http_factory or self._default_http_factory
        self._browser_factory = browser_factory or self._default_browser_factory
        self._target_admission = target_admission
        self._page_preparer = page_preparer
        self._cookies = cookies or []
        self._sleep = sleep or asyncio.sleep

        self._http_ctx: Any = None
        self._http: Any = None
        self._browser: Any = None
        self._http_lock = asyncio.Lock()
        self._browser_lock = asyncio.Lock()
        self._http_loop: asyncio.AbstractEventLoop | None = None
        self._browser_loop: asyncio.AbstractEventLoop | None = None
        self._slots_loop: asyncio.AbstractEventLoop | None = None
        self._limiter = HostRateLimiter(config.per_host_min_interval)
        self._host_slots: LRUCache[str, asyncio.Semaphore] = LRUCache(maxsize=512)
        self._browser_page_sem = asyncio.Semaphore(max(1, int(config.browser_max_pages)))
        # 短 TTL 准入缓存（30s），消除进程级永久豁免 DNS rebinding 风险。
        self._admitted_browser_origins: TTLCache[tuple[str, str, int], bool] = TTLCache(
            maxsize=1024, ttl=30.0
        )
        self._browser_origin_locks: LRUCache[tuple[str, str, int], asyncio.Lock] = LRUCache(
            maxsize=512
        )

    # ── 会话生命周期 ─────────────────────────

    def _default_http_factory(self) -> Any:
        from curl_cffi.requests import AsyncSession

        kwargs: dict[str, Any] = {
            "impersonate": self._config.http_impersonate,
            "timeout": self._config.timeout,
        }
        if self._config.egress_proxy:
            kwargs["proxy"] = self._config.egress_proxy
        return AsyncSession(**kwargs)

    def _default_browser_factory(self) -> Any:
        return _PlaywrightBrowserSession(
            self._config,
            cookies=self._cookies,
            egress_proxy=self._config.egress_proxy,
            target_admission=self._target_admission,
            guard_context_setup=self._guard_context_setup,
        )

    async def start(self) -> None:
        await self._ensure_http()

    async def close(self) -> None:
        await self._close_http()
        await self._close_browser()

    async def _close_http(self) -> None:
        ctx, self._http_ctx, self._http = self._http_ctx, None, None
        if ctx is None:
            return
        try:
            await ctx.__aexit__(None, None, None)
        except Exception as exc:  # pragma: no cover - 关闭失败不值得中断调用方
            log.debug("关闭 HTTP 会话时出错: %s", exc)

    async def _close_browser(self) -> None:
        browser, self._browser = self._browser, None
        self._admitted_browser_origins.clear()
        if browser is None:
            return
        try:
            await browser.close()
        except Exception as exc:  # pragma: no cover
            log.debug("关闭浏览器会话时出错: %s", exc)

    def _get_http_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            return self._http_lock
        bound = getattr(self._http_lock, "_loop", None)
        if bound is not None and bound is not loop:
            self._http_lock = asyncio.Lock()
        return self._http_lock

    def _get_browser_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            return self._browser_lock
        bound = getattr(self._browser_lock, "_loop", None)
        if bound is not None and bound is not loop:
            self._browser_lock = asyncio.Lock()
        return self._browser_lock

    async def _ensure_http(self) -> Any:
        async with self._get_http_lock():
            loop = asyncio.get_running_loop()
            if self._http_loop is not None and self._http_loop is not loop:
                # 事件循环换了（测试/重启），旧 HTTP 会话作废，避免跨循环使用。
                await self._close_http()
            self._http_loop = loop
            if self._http is not None:
                return self._http
            ctx = self._http_factory()
            try:
                session = await ctx.__aenter__()
            except BaseException:
                self._http_ctx = None
                self._http = None
                raise
            self._http_ctx = ctx
            self._http = session
            return self._http

    async def _ensure_browser(self) -> Any:
        async with self._get_browser_lock():
            loop = asyncio.get_running_loop()
            sem_loop = getattr(self._browser_page_sem, "_loop", None)
            if (self._browser_loop is not None and self._browser_loop is not loop) or (
                sem_loop is not None and sem_loop is not loop
            ):
                await self._close_browser()
                self._browser_page_sem = asyncio.Semaphore(
                    max(1, int(self._config.browser_max_pages))
                )
                self._browser_origin_locks.clear()
            self._browser_loop = loop
            if self._browser is not None:
                is_connected = getattr(self._browser, "is_connected", None)
                if not callable(is_connected) or is_connected():
                    return self._browser
                log.warning("检测到 Playwright 浏览器已断开连接，准备重建")
                await self._close_browser()
            browser = self._browser_factory()
            try:
                await browser.start()
            except BaseException:
                try:
                    await asyncio.shield(browser.close())
                except BaseException:
                    pass
                raise
            self._browser = browser
            return browser

    # ── 对外唯一入口 ─────────────────────────

    async def fetch(
        self, url: str, *, allow_browser: bool = True, browser_first: bool = False
    ) -> PageFetch:
        """取一页：先 HTTP，必要时升级浏览器。永不抛异常，失败落在 ``reason``。

        ``browser_first`` 用于已经确认整站要 JS 的场景，跳过必输的 HTTP 快失败。
        """
        host = (urlparse(url).hostname or "").lower()
        if browser_first and allow_browser:
            async with self._slot(host):
                return await self._browser_fetch(url)
        page = await self._http_fetch(url)
        if not allow_browser or not self._should_escalate(page):
            return page
        log.info("HTTP 未拿到内容，升级浏览器: %s (%s)", url, page.reason or "js_shell")
        # 浏览器那一段单独占槽；HTTP 链按每一跳自己的 host 占槽，跨站重定向才不会
        # 让目标站无限流，也不会出现 A 等 B、B 等 A 的死锁。
        async with self._slot(host):
            browser_page = await self._browser_fetch(url)
        if browser_page.ok or not page.ok:
            return browser_page
        return page

    def _slot(self, host: str) -> asyncio.Semaphore:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and self._slots_loop is not loop:
            self._host_slots.clear()
            self._slots_loop = loop
        slot = self._host_slots.get(host)
        if slot is None:
            slot = asyncio.Semaphore(max(1, self._config.per_host_concurrency))
            self._host_slots[host] = slot
        return slot

    def _should_escalate(self, page: PageFetch) -> bool:
        if not self._config.browser_fallback:
            return False
        if not self._config.http_first:
            return True
        if page.reason is FailureReason.BLOCKED:
            return True
        if page.reason is FailureReason.TIMEOUT:
            return True
        if page.ok:
            return _looks_like_empty_shell(page.html)
        if page.reason is FailureReason.HTTP_ERROR and page.status in (403, 429, 503):
            return True
        return False

    # ── HTTP 路径 ────────────────────────────

    async def _http_fetch(self, url: str) -> PageFetch:
        attempts = max(0, int(self._config.max_retries)) + 1
        last: PageFetch | None = None
        for attempt in range(attempts):
            started = time.monotonic()
            page, retry_after = await self._http_fetch_chain(url, started)
            last = page
            if page.ok or not self._retryable(page):
                return page
            if attempt + 1 < attempts:
                delay = retry_after if retry_after is not None else self._backoff_delay(attempt)
                log.info(
                    "HTTP 重试 %s (%s, status=%s, %.2fs)",
                    url,
                    page.reason.value if page.reason else "unknown",
                    page.status,
                    delay,
                )
                await self._sleep(delay)
        assert last is not None
        return last

    async def _perform_http_request(self, session: Any, url: str) -> Any:
        """优先使用 curl_cffi 流式读取并强制 5 MiB 硬上限；兼容离线测试桩的 get()。"""
        cookie_header = _http_cookie_header(self._cookies, url)
        req_headers = {"Cookie": cookie_header} if cookie_header else None
        stream_fn = getattr(session, "stream", None)
        if callable(stream_fn):
            stream_kwargs: dict[str, Any] = {
                "timeout": self._config.timeout,
                "allow_redirects": False,
            }
            if req_headers:
                stream_kwargs["headers"] = req_headers
            async with stream_fn("GET", url, **stream_kwargs) as resp:
                self._validate_response_peer_ip(resp)
                status = int(getattr(resp, "status_code", getattr(resp, "status", 0)) or 0)
                headers = dict(getattr(resp, "headers", None) or {})
                final_url = str(getattr(resp, "url", url) or url)
                if status in _REDIRECT_STATUSES:
                    return _SimpleHttpResponse(
                        status=status, html_content="", url=final_url, headers=headers
                    )
                content_type = _header_get(headers, "content-type")
                if _is_binary_content_type(content_type):
                    raise _BinaryContentError(f"非文本响应类型: {content_type}")
                if _content_length_exceeds(headers, _MAX_PAGE_BYTES):
                    raise _ResponseTooLargeError(f"响应体超过上限 {_MAX_PAGE_BYTES} 字节")
                buf = bytearray()
                async for chunk in resp.aiter_content():
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > _MAX_PAGE_BYTES:
                        raise _ResponseTooLargeError(f"响应体超过上限 {_MAX_PAGE_BYTES} 字节")
                html = _safe_decode(buf, getattr(resp, "encoding", None))
                return _SimpleHttpResponse(
                    status=status, html_content=html, url=final_url, headers=headers
                )

        # 兼容仅实现 get() 的离线测试桩
        get_sig = inspect.signature(session.get)
        get_kwargs: dict[str, Any] = {"timeout": self._config.timeout}
        if "allow_redirects" in get_sig.parameters:
            get_kwargs["allow_redirects"] = False
        else:
            get_kwargs["follow_redirects"] = False
        accepts_headers = "headers" in get_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in get_sig.parameters.values()
        )
        if req_headers and accepts_headers:
            get_kwargs["headers"] = req_headers
        response = await session.get(url, **get_kwargs)
        self._validate_response_peer_ip(response)
        headers = getattr(response, "headers", None) or {}
        if _is_binary_content_type(_header_get(headers, "content-type")):
            raise _BinaryContentError("非文本响应类型")
        if _content_length_exceeds(headers, _MAX_PAGE_BYTES):
            raise _ResponseTooLargeError(f"响应体超过上限 {_MAX_PAGE_BYTES} 字节")
        return response

    def _validate_response_peer_ip(self, response: Any) -> None:
        """Validate connected peer IP for curl_cffi (`primary_ip`) or httpx (`network_stream`)."""
        if self._target_admission is None:
            return
        if bool(getattr(self._config, "egress_proxy", "")):
            return
        raw_peer = getattr(response, "primary_ip", None)
        if isinstance(raw_peer, bytes):
            peer_ip = raw_peer.decode("ascii", errors="ignore").strip()
        elif isinstance(raw_peer, str):
            peer_ip = raw_peer.strip()
        else:
            peer_ip = ""
        if peer_ip:
            self._target_admission.validate_peer_ip(peer_ip)
            return
        from magnet_harvester.utils.url_validator import validate_httpx_response_peer

        validate_httpx_response_peer(response, self._target_admission, using_proxy=False)

    async def _http_fetch_chain(self, url: str, started: float) -> tuple[PageFetch, float | None]:
        """逐跳取页：每一跳都先准入再发请求，最多跟随 _MAX_REDIRECTS 次；返回 (PageFetch, retry_after)。"""
        current = url
        redirects = 0
        while True:
            host = (urlparse(current).hostname or "").lower()
            async with self._slot(host):
                await self._limiter.wait(host)
                try:
                    session = await self._ensure_http()
                    response = await self._perform_http_request(session, current)
                except Exception as exc:
                    return self._failure_from_exception(current, exc, started), None

            status = int(getattr(response, "status", getattr(response, "status_code", 0)) or 0)
            if status not in _REDIRECT_STATUSES:
                headers = getattr(response, "headers", None) or {}
                retry_after = (
                    _parse_retry_after(_header_get(headers, "retry-after"))
                    if status in (429, 503)
                    else None
                )
                return self._page_from_response(current, response, started), retry_after

            location = _redirect_location(response)
            if not location:
                return (
                    PageFetch(
                        url=current,
                        status=status,
                        via="http",
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        reason=FailureReason.HTTP_ERROR,
                        message=f"HTTP {status} 缺少 Location",
                    ),
                    None,
                )

            target = urljoin(current, location)
            if redirects >= _MAX_REDIRECTS:
                return (
                    PageFetch(
                        url=target,
                        status=status,
                        via="http",
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        reason=FailureReason.HTTP_ERROR,
                        message=f"重定向次数超过上限: {_MAX_REDIRECTS}",
                    ),
                    None,
                )

            if self._target_admission is not None:
                try:
                    await self._target_admission.admit(target)
                except Exception as exc:
                    return (
                        PageFetch(
                            url=target,
                            status=status,
                            via="http",
                            elapsed_ms=int((time.monotonic() - started) * 1000),
                            reason=FailureReason.UNSAFE_URL,
                            message=f"重定向到不安全地址: {exc}"[:300],
                        ),
                        None,
                    )

            redirects += 1
            current = target

    @staticmethod
    def _retryable(page: PageFetch) -> bool:
        if page.reason is FailureReason.TIMEOUT:
            return True
        if page.status in (429, 500, 502, 503, 504):
            return True
        return False

    def _backoff_delay(self, attempt: int) -> float:
        base = max(0.1, float(self._config.retry_backoff))
        return min(8.0, base * (2**attempt)) + random.uniform(0, base / 2)

    def _page_from_response(self, url: str, response: Any, started: float) -> PageFetch:
        status = int(getattr(response, "status", getattr(response, "status_code", 0)) or 0)
        html = _response_html(response)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if (
            len(html) * 4 > _MAX_PAGE_BYTES
            and len(html.encode("utf-8", errors="ignore")) > _MAX_PAGE_BYTES
        ):
            return PageFetch(
                url=url,
                status=status,
                via="http",
                elapsed_ms=elapsed_ms,
                reason=FailureReason.HTTP_ERROR,
                message=f"响应体超过上限 {_MAX_PAGE_BYTES} 字节",
            )
        final_url = str(getattr(response, "url", url) or url)
        if 200 <= status < 400:
            if _looks_like_challenge(html):
                return PageFetch(
                    url=final_url,
                    status=status,
                    html=html,
                    via="http",
                    elapsed_ms=elapsed_ms,
                    reason=FailureReason.BLOCKED,
                    message=f"HTTP {status} 人机校验页",
                )
            return PageFetch(url=final_url, status=status, html=html, elapsed_ms=elapsed_ms)
        reason = FailureReason.BLOCKED if status in (403, 429, 503) else FailureReason.HTTP_ERROR
        return PageFetch(
            url=final_url,
            status=status,
            html=html,
            elapsed_ms=elapsed_ms,
            reason=reason,
            message=f"HTTP {status}",
        )

    def _failure_from_exception(self, url: str, exc: Exception, started: float) -> PageFetch:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if isinstance(exc, (_ResponseTooLargeError, _BinaryContentError)):
            return PageFetch(
                url=url,
                elapsed_ms=elapsed_ms,
                reason=FailureReason.HTTP_ERROR,
                message=str(exc)[:300],
            )
        name = type(exc).__name__.lower()
        text = str(exc) or name
        if _is_timeout_exception(exc):
            return PageFetch(
                url=url,
                elapsed_ms=elapsed_ms,
                reason=FailureReason.TIMEOUT,
                message=f"请求超时（{self._config.timeout}s）",
            )
        return PageFetch(
            url=url,
            elapsed_ms=elapsed_ms,
            reason=FailureReason.HTTP_ERROR,
            message=f"{name}: {text}"[:300],
        )

    # ── 浏览器路径 ───────────────────────────

    async def _browser_fetch(self, url: str) -> PageFetch:
        host = (urlparse(url).hostname or "").lower()
        attempts = max(0, int(self._config.max_retries)) + 1
        last: PageFetch | None = None
        for attempt in range(attempts):
            await self._limiter.wait(host)
            started = time.monotonic()
            browser: Any = None
            try:
                browser = await self._ensure_browser()
                kwargs: dict[str, Any] = {
                    "timeout": self._config.timeout * 1000,
                    "network_idle": self._config.wait_until == "networkidle",
                    "wait": int(self._config.delay_before_return_html * 1000),
                    "disable_resources": self._config.disable_resources,
                }
                if self._page_preparer is not None:
                    kwargs["page_action"] = self._page_preparer.prepare
                if self._target_admission is not None:
                    kwargs["page_setup"] = self._guard_page_setup
                async with self._browser_page_sem:
                    response = await browser.fetch(url, **kwargs)
            except _SSRFBlockedError as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                return PageFetch(
                    url=url,
                    via="browser",
                    elapsed_ms=elapsed_ms,
                    reason=FailureReason.UNSAFE_URL,
                    message=str(exc)[:300],
                )
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                log.warning("浏览器取页失败 %s: %s", url, exc)
                if browser is not None:
                    async with self._get_browser_lock():
                        if self._browser is browser:
                            is_connected = getattr(browser, "is_connected", None)
                            if callable(is_connected) and not is_connected():
                                await self._close_browser()
                is_timeout = _is_timeout_exception(exc)
                last = PageFetch(
                    url=url,
                    via="browser",
                    elapsed_ms=elapsed_ms,
                    reason=(
                        FailureReason.TIMEOUT if is_timeout else FailureReason.BROWSER_UNAVAILABLE
                    ),
                    message=(
                        f"浏览器请求超时（{self._config.timeout}s）: {exc}"[:300]
                        if is_timeout
                        else f"{type(exc).__name__}: {exc}"[:300]
                    ),
                )
                if attempt + 1 < attempts:
                    backoff = self._backoff_delay(attempt)
                    log.info("浏览器取页重试 %s，%.2fs 后再试", url, backoff)
                    await self._sleep(backoff)
                continue
            page = self._page_from_response(url, response, started)
            page.via = "browser"
            if page.reason is FailureReason.BLOCKED:
                page.message = page.message or "浏览器拿到人机校验页"
            return page
        assert last is not None
        return last

    @staticmethod
    async def _safe_close_page(popup_page: Any) -> None:
        try:
            await popup_page.close()
        except Exception as exc:  # pragma: no cover
            log.debug("关闭浏览器弹窗页面失败: %s", exc)

    def _install_popup_guard(self, context: Any, main_page: Any) -> None:
        """监听 context 的 page 事件，立即关闭所有非主页面弹窗（阻断 window.open 绕过）。"""
        on_fn = getattr(context, "on", None)
        if not callable(on_fn):
            return

        def _on_new_page(new_page: Any) -> None:
            if new_page is main_page:
                return
            close_fn = getattr(new_page, "close", None)
            if not callable(close_fn):
                return
            log.warning("阻止并关闭浏览器弹窗页面: %s", getattr(new_page, "url", ""))
            try:
                BGTaskManager.spawn(self._safe_close_page(new_page), name="close-browser-popup")
            except RuntimeError:
                pass

        on_fn("page", _on_new_page)

    async def _install_ws_guard(self, context: Any, admission: Any | None) -> None:
        """原生 Playwright 1.48+ WebSocket 路由：禁止页面脚本借 ws:// 探测内网/本机端口。"""
        route_ws = getattr(context, "route_web_socket", None)
        if callable(route_ws) and admission is not None:

            async def _ws_handler(ws_route: Any) -> None:
                log.warning("阻止浏览器 WebSocket 连接 %s", getattr(ws_route, "url", ""))
                await ws_route.close()

            await route_ws("**/*", _ws_handler)

    async def _guard_context_setup(
        self,
        context: Any,
        page: Any,
        nav_state: dict[str, Any],
    ) -> None:
        """原生 Playwright Context/Page 守卫：拦截弹窗、WebSocket、30x 重定向与不安全子请求。"""
        self._install_popup_guard(context, page)
        await self._install_ws_guard(context, self._target_admission)
        await self._install_page_route_guard(
            page, context=context, admission=self._target_admission, nav_state=nav_state
        )

    async def _guard_page_setup(self, page: Any) -> None:
        """兼容测试直接调用的页面级守卫；同步补挂弹窗关闭、WebSocket 拦截与 init_script。"""
        context = getattr(page, "context", None)
        self._install_popup_guard(context, page)
        await self._install_ws_guard(context, self._target_admission)
        await self._install_page_route_guard(
            page, context=context, admission=self._target_admission, nav_state=None
        )
        add_init_script = getattr(context, "add_init_script", None)
        if callable(add_init_script):
            try:
                await add_init_script(_DISABLE_SERVICE_WORKER_SCRIPT)
            except Exception as exc:
                log.warning("禁用 Service Worker 失败 %s: %s", page, exc)

    async def _install_page_route_guard(
        self,
        page: Any,
        *,
        context: Any | None = None,
        admission: Any | None,
        nav_state: dict[str, Any] | None,
    ) -> None:
        async def _route_handler(route: Any) -> None:
            req = route.request
            target = str(req.url)
            resource_type = str(getattr(req, "resource_type", "") or "").lower()
            disable_resources = (
                bool(nav_state.get("disable_resources"))
                if nav_state is not None
                else self._config.disable_resources
            )

            # 非导航多媒体/字体在 disable_resources 开启时直接阻断，节省带宽并防大资源 OOM
            is_nav_fn = getattr(req, "is_navigation_request", None)
            is_nav = bool(is_nav_fn()) if callable(is_nav_fn) else False
            main_frame = getattr(page, "main_frame", None)
            req_frame = getattr(req, "frame", None)
            if main_frame is not None:
                is_main_nav = is_nav and req_frame == main_frame
            else:
                req_page = getattr(req_frame, "page", None) if req_frame is not None else None
                is_main_nav = is_nav and (req_page is None or req_page is page)

            if disable_resources and not is_nav and resource_type in _BLOCKED_RESOURCE_TYPES:
                await route.abort()
                return

            if admission is not None:
                try:
                    await self._admit_browser_target(admission, target)
                except Exception as exc:
                    log.warning("阻止不安全的浏览器请求 %s: %s", target, exc)
                    if is_main_nav and nav_state is not None:
                        nav_state["ssrf_error"] = f"不安全的浏览器请求: {exc}"
                    await self._safe_abort(route, "blockedbyclient")
                    return

            # 若不具备 route.fetch（如离线最小测试桩），直接放行；配置 egress_proxy 时仍走 route.fetch 逐跳准入与体积限制
            fetch_fn = getattr(route, "fetch", None)
            if admission is None or not callable(fetch_fn):
                await route.continue_()
                return

            parsed = urlparse(target)
            if parsed.scheme.lower() in {"data", "blob"}:
                await route.continue_()
                return

            # 主框架导航：单跳 max_redirects=0，若为合法 3xx 交由外层 page.goto() 续跳保证 baseURI/Cookie
            if is_main_nav and nav_state is not None and nav_state.get("in_outer_goto"):
                try:
                    resp = await fetch_fn(max_redirects=0)
                except Exception as exc:
                    log.warning("浏览器主导航抓取失败 %s: %s", target, exc)
                    await self._safe_abort(route, "failed")
                    return
                status = int(getattr(resp, "status", 0) or 0)
                headers = dict(getattr(resp, "headers", None) or {})
                if status in _REDIRECT_STATUSES:
                    location = _header_get(headers, "location")
                    if not location:
                        await route.fulfill(response=resp, headers=_strip_location_headers(headers))
                        return
                    next_url = urljoin(target, location)
                    if urlparse(next_url).scheme.lower() not in {"http", "https"}:
                        nav_state["ssrf_error"] = f"禁止非 HTTP(S) 重定向协议: {next_url}"
                        await self._safe_abort(route, "blockedbyclient")
                        return
                    try:
                        await self._admit_browser_target(admission, next_url)
                    except Exception as exc:
                        nav_state["ssrf_error"] = f"浏览器主导航重定向到不安全地址: {exc}"
                        await self._safe_abort(route, "blockedbyclient")
                        return
                    nav_state["pending_redirect"] = (next_url, target)
                    await self._safe_abort(route, "aborted")
                    return

                if await self._response_exceeds_limit(
                    resp, headers, _MAX_PAGE_BYTES, reject_binary=True
                ):
                    await self._safe_abort(route, "blockedbyclient")
                    return
                await route.fulfill(response=resp, headers=_strip_location_headers(headers))
                return

            # 子请求 / iframe / 加载后二次跳转：逐跳 max_redirects=0 + 跨源剥离凭据 + 301/302/303 降级 GET
            current_url = target
            current_method = str(getattr(req, "method", "GET") or "GET").upper()
            current_headers = dict(getattr(req, "headers", None) or {})
            current_body = getattr(req, "post_data_buffer", None)
            if current_body is None:
                current_body = getattr(req, "post_data", None)

            for hop in range(_MAX_REDIRECTS + 1):
                try:
                    if hop == 0:
                        resp = await fetch_fn(max_redirects=0)
                    else:
                        fetch_kwargs: dict[str, Any] = {
                            "url": current_url,
                            "method": current_method,
                            "headers": current_headers,
                            "max_redirects": 0,
                        }
                        if current_body is not None:
                            fetch_kwargs["post_data"] = current_body
                        resp = await fetch_fn(**fetch_kwargs)
                except Exception as exc:
                    log.warning("浏览器子请求抓取失败 %s: %s", current_url, exc)
                    await self._safe_abort(route, "failed")
                    return

                status = int(getattr(resp, "status", 0) or 0)
                headers = dict(getattr(resp, "headers", None) or {})
                if status not in _REDIRECT_STATUSES:
                    if await self._response_exceeds_limit(
                        resp,
                        headers,
                        _MAX_PAGE_BYTES,
                        reject_binary=bool(is_nav or disable_resources),
                    ):
                        await self._safe_abort(route, "blockedbyclient")
                        return
                    await route.fulfill(response=resp, headers=_strip_location_headers(headers))
                    return

                location = _header_get(headers, "location")
                if not location or hop >= _MAX_REDIRECTS:
                    await self._safe_abort(route, "blockedbyclient")
                    return
                next_url = urljoin(current_url, location)
                if urlparse(next_url).scheme.lower() not in {"http", "https"}:
                    await self._safe_abort(route, "blockedbyclient")
                    return
                try:
                    await self._admit_browser_target(admission, next_url)
                except Exception as exc:
                    log.warning("阻止浏览器子请求重定向到不安全地址 %s: %s", next_url, exc)
                    await self._safe_abort(route, "blockedbyclient")
                    return
                current_method, current_headers, current_body = _prepare_redirect_request(
                    status,
                    current_method,
                    current_headers,
                    current_body,
                    current_url,
                    next_url,
                )
                current_url = next_url

        target_ctx = context if context is not None else getattr(page, "context", None)
        context_route = getattr(target_ctx, "route", None)
        if callable(context_route):
            await context_route("**/*", _route_handler)
        else:
            await page.route("**/*", _route_handler)

    @staticmethod
    async def _response_exceeds_limit(
        resp: Any, headers: dict[str, str], limit: int, *, reject_binary: bool = True
    ) -> bool:
        if reject_binary and _is_binary_content_type(_header_get(headers, "content-type")):
            return True
        if _content_length_exceeds(headers, limit):
            return True
        body_fn = getattr(resp, "body", None)
        if callable(body_fn):
            res = body_fn()
            raw = await res if hasattr(res, "__await__") else res
            if isinstance(raw, (bytes, bytearray)) and len(raw) > limit:
                return True
        return False

    @staticmethod
    async def _safe_abort(route: Any, error_code: str) -> None:
        try:
            await route.abort(error_code)
        except TypeError:
            await route.abort()

    async def _admit_browser_target(self, admission: Any, target: str) -> None:
        parsed = urlparse(target)
        if parsed.scheme.lower() in {"data", "blob"}:
            return
        validate_crawl_url(target, allow_fake_ip=self._config.allow_fake_ip)
        origin = _origin_tuple(target)
        if origin in self._admitted_browser_origins:
            return
        loop = asyncio.get_running_loop()
        lock = self._browser_origin_locks.get(origin)
        if lock is None or getattr(lock, "_loop", None) not in (None, loop):
            lock = asyncio.Lock()
            self._browser_origin_locks[origin] = lock
        async with lock:
            if origin in self._admitted_browser_origins:
                return
            await admission.admit(target)
            self._admitted_browser_origins[origin] = True


def _response_html(response: Any) -> str:
    for attr in ("html_content", "text"):
        value = getattr(response, attr, "")
        if isinstance(value, str) and value:
            return value
    body = getattr(response, "body", b"")
    if isinstance(body, (bytes, bytearray)):
        return _safe_decode(body, getattr(response, "encoding", None))
    return str(body or "")
