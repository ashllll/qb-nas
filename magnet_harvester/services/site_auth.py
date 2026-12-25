"""
SiteAuth — 站点 Cookie 注入与自动登录支持。

使用 Pydantic TypeAdapter(dict[str, str]) 校验 JSON 结构，使用标准库
http.cookies.SimpleCookie 解析 Cookie，畸形项记告警跳过不打挂启动，
并补齐安全的浏览器默认标志（secure / httpOnly / sameSite）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie

from pydantic import TypeAdapter, ValidationError

log = logging.getLogger(__name__)

_SITE_COOKIES_ADAPTER: TypeAdapter[dict[str, str]] = TypeAdapter(dict[str, str])


@dataclass(frozen=True)
class SiteAuth:
    """Builds browser cookies for authenticated crawl sessions."""

    site_cookies: dict[str, str]

    @classmethod
    def from_raw(cls, raw: str) -> "SiteAuth":
        return cls(parse_site_cookies(raw))

    def browser_cookies(self) -> list[dict]:
        cookies = build_browser_cookies(self.site_cookies)
        if cookies:
            log.info(
                "已加载 %s 个站点 cookie，覆盖 %s 个域名",
                len(cookies),
                len(self.site_cookies),
            )
        return cookies


def parse_site_cookies(raw: str) -> dict[str, str]:
    """用 Pydantic TypeAdapter(dict[str, str]) 严格校验 SITE_COOKIES JSON 结构。"""
    if not raw or not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = _SITE_COOKIES_ADAPTER.validate_json(raw)
    except ValidationError:
        log.warning("SITE_COOKIES JSON 解析或类型校验失败（需为 {域名: Cookie串} 映射）")
        return {}
    clean: dict[str, str] = {}
    for domain, cookie_str in parsed.items():
        d = domain.strip()
        c = cookie_str.strip()
        if not d or not c or any(ord(ch) < 32 or ord(ch) == 127 for ch in d + c):
            log.warning("SITE_COOKIES 跳过畸形域名项：%r", domain[:64])
            continue
        clean[d] = c
    return clean


def build_browser_cookies(site_cookies: dict[str, str]) -> list[dict]:
    """Build all configured site cookies in Playwright format with safe defaults."""
    cookies: list[dict] = []
    for domain, cookie_str in site_cookies.items():
        if not domain or not cookie_str:
            continue
        cookies.extend(_parse_cookie_string(cookie_str, domain))
    return cookies


def _parse_cookie_string(raw: str, domain: str) -> list[dict]:
    """基于标准库 SimpleCookie 解析 Cookie 串，并为每个 Cookie 补齐安全标志。"""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except CookieError:
        # 兼容部分站点含非标准字符的 Cookie 值：逐段容错解析
        jar = SimpleCookie()
        for segment in raw.split(";"):
            segment = segment.strip()
            if "=" not in segment:
                continue
            try:
                jar.load(segment)
            except CookieError:
                name, _, value = segment.partition("=")
                name = name.strip()
                value = value.strip()
                if name and not any(ch.isspace() for ch in name):
                    jar[name] = value

    is_local = domain.lstrip(".").lower() in {"localhost", "127.0.0.1", "::1"}
    result: list[dict] = []
    for name, morsel in jar.items():
        clean_name = name.strip()
        if not clean_name:
            continue
        result.append(
            {
                "name": clean_name,
                "value": morsel.value,
                "domain": domain,
                "path": "/",
                "secure": not is_local,
                "httpOnly": True,
                "sameSite": "Lax",
            }
        )
    return result
