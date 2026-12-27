"""
SiteAuth — 站点 Cookie 注入与自动登录支持。

使用 Pydantic TypeAdapter(dict[str, str]) 校验 JSON 结构，直接按 ``;`` 拆段解析
Cookie 请求头格式（避免 ``SimpleCookie.load`` 遇 ``version``/``path``/``[``/``"``
时静默截断后续 Cookie），并补齐安全的浏览器默认标志（secure / httpOnly / sameSite）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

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
    """按 Cookie 请求头分号语义拆段解析，避免 SimpleCookie 保留字/特殊字符截断后续 Cookie。"""
    is_local = domain.lstrip(".").lower() in {"localhost", "127.0.0.1", "::1"}
    parsed_map: dict[str, str] = {}
    for segment in raw.split(";"):
        segment = segment.strip()
        if "=" not in segment:
            continue
        name, _, value = segment.partition("=")
        clean_name = name.strip()
        clean_value = value.strip()
        if not clean_name or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean_name
        ):
            continue
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean_value):
            continue
        parsed_map[clean_name] = clean_value

    return [
        {
            "name": clean_name,
            "value": clean_value,
            "domain": domain,
            "path": "/",
            "secure": not is_local,
            "httpOnly": True,
            "sameSite": "Lax",
        }
        for clean_name, clean_value in parsed_map.items()
    ]
