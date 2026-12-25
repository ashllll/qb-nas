"""Infohash 归一化 — 同一个种子只有一个键。

用户/站点给出的 btih 有多种写法：大写或小写 hex、32 位 base32、URL 编码、
带 ``magnet:?xt=urn:btih:`` 前缀或裸哈希。资源库以 infohash 为主键，
所以每个入口（Mac 上报、页面抓取、手动粘贴）都必须归一到同一形式：

    40 位大写 hex

严格校验尾部边界（``(?![0-9A-Za-z])``），杜绝超长或 36 位非法串被静默截断为 32/40 位。
"""

from __future__ import annotations

import base64
import binascii
import html
import re
import urllib.parse

_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_CANONICAL_RE = re.compile(r"^[0-9A-F]{40}$")
_BASE32_RE = re.compile(r"^[A-Za-z2-7]{32}$")
_HEX_LIKE32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
# 严格尾部负前瞻：禁止 41 位 hex 或 36 位非法串被静默截断前 40 / 32 位
_BTIH_RE = re.compile(
    r"btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})(?![0-9A-Za-z])",
    re.IGNORECASE,
)


def extract_btih(magnet_or_text: str) -> str | None:
    """从 magnet URL 或含 xt=urn:btih:... 的文本中提取并归一化唯一合法 40 位大写 hex。"""
    if not magnet_or_text or not isinstance(magnet_or_text, str):
        return None
    cleaned = html.unescape(magnet_or_text.strip()).strip("'\" \t\r\n")
    if not cleaned:
        return None
    # 优先走标准 RFC 3986 query 参数精确 fullmatch，避免子串误匹配或超长截断
    if cleaned.lower().startswith("magnet:?"):
        query = urllib.parse.urlsplit(cleaned).query
        for pair in query.split("&"):
            if not pair:
                continue
            k, sep, v = pair.partition("=")
            if not sep or urllib.parse.unquote(k).strip().lower() != "xt":
                continue
            xt_val = urllib.parse.unquote(v).strip()
            if xt_val.lower().startswith("urn:btih:"):
                token = xt_val[9:]
                normalized = _normalize_token(token)
                if normalized is not None:
                    return normalized
        return None
    return normalize_infohash(cleaned)


def normalize_infohash(value: str | None) -> str | None:
    """把任意 btih 写法归一成 40 位大写 hex；无法识别或超长非法返回 None。"""
    if not value or not isinstance(value, str):
        return None
    for candidate in _candidates(value):
        normalized = _normalize_token(candidate)
        if normalized is not None:
            return normalized
    return None


def is_valid_infohash(value: str | None) -> bool:
    """判断一个值是否已经是归一化后的 40 位 hex。"""
    return bool(value) and bool(_CANONICAL_RE.match(value or ""))


def _candidates(value: str):
    """按「先 BTIH 严格参数取值，再整体」的顺序产出候选 token。"""
    text = html.unescape(value.strip()).strip("'\" \t\r\n")
    if not text:
        return
    # 若为 magnet:? URL，严格按 query 的 xt 参数完整值校验，绝不对超长串做局部截断
    if text.lower().startswith("magnet:?"):
        query = urllib.parse.urlsplit(text).query
        for pair in query.split("&"):
            if not pair:
                continue
            k, sep, v = pair.partition("=")
            if not sep or urllib.parse.unquote(k).strip().lower() != "xt":
                continue
            xt_val = urllib.parse.unquote(v).strip()
            if xt_val.lower().startswith("urn:btih:"):
                yield xt_val[9:]
        return

    decoded = urllib.parse.unquote(text)
    for source in (text, decoded):
        match = _BTIH_RE.search(source)
        if match:
            yield match.group(1)
    for source in (text, decoded):
        if source.lower().startswith("magnet:") or "btih:" in source.lower():
            continue
        token = source.strip()
        if token:
            yield token


def _normalize_token(token: str) -> str | None:
    if _HEX40_RE.fullmatch(token):
        return token.upper()
    if _BASE32_RE.fullmatch(token):
        if _HEX_LIKE32_RE.fullmatch(token):
            return None
        return _base32_to_hex(token)
    return None


def _base32_to_hex(token: str) -> str | None:
    try:
        raw = base64.b32decode(token.upper())
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 20:
        return None
    return raw.hex().upper()
