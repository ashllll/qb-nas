"""
MagnetParser — 磁力链接解析与提取工具

使用已安装的 ``scrapling.Selector`` 提取 HTML 属性与文本节点（替代 3 倍整页字符串拷贝），
结合内部宽候选正则 + ``urllib.parse.urlsplit`` + 共享 ``extract_btih`` 精确提取：
- 支持 `dn`/`tr` 在 `xt` 之前的任意参数顺序
- 支持文件名中含括号 `)`（如 `Movie.(2024).2160p`）不被截断误杀 4K 标识
- 支持 JSON `\\u0026` 转义精准还原
- 支持最长 2048 字节大小写精确的 Base64 编码磁力（`bWFnbmV0...`）
"""

from __future__ import annotations

import base64
import binascii
import html
import logging
import re
import urllib.parse
from collections.abc import Iterable
from typing import List, Optional, Set

from scrapling import Selector

from magnet_harvester.utils.infohash import extract_btih as _extract_btih
from magnet_harvester.utils.infohash import normalize_infohash as _normalize_infohash

log = logging.getLogger(__name__)

# ── 正则表达式 ──────────────────────────────

BTIH_VALUE_PATTERN = r"(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})"

# 保留对外导出的严格 MAGNET_RE（维护既有单测契约）
MAGNET_RE = re.compile(
    rf'magnet:\?xt=urn:btih:{BTIH_VALUE_PATTERN}(?![a-zA-Z0-9])(?:[^\s\'"<>\)]+)?',
    re.IGNORECASE,
)

# 内部页面粗提取正则：允许 dn/tr 在 xt 之前，允许文件名含括号 `)`，再交 urlsplit + extract_btih 精确校验
_CANDIDATE_MAGNET_RE = re.compile(
    r"""magnet:\?[^\s'"<>]+""",
    re.IGNORECASE,
)

HASH_RE = re.compile(rf"btih:({BTIH_VALUE_PATTERN})(?![a-zA-Z0-9])", re.IGNORECASE)

# Base64 区分大小写：'magnet' 的严格 Base64 前缀恒为 bWFnbmV0，长度上限放宽至 2048 支持多 tracker 磁力
BASE64_MAGNET_RE = re.compile(
    r"bWFnbmV0[A-Za-z0-9+/]{10,2040}={0,2}",
)

JSON_MAGNET_RE = re.compile(
    r'"(magnet:\?[^"\\]*(?:\\.[^"\\]*)*)"|\'(magnet:\?[^\'\\]*(?:\\.[^\'\\]*)*)\'',
    re.IGNORECASE,
)

BTIH_PATTERN_RE = re.compile(
    rf"btih:({BTIH_VALUE_PATTERN})(?![a-zA-Z0-9])",
    re.IGNORECASE,
)

BASE64_MIN_LENGTH = 20
BASE64_MAX_LENGTH = 2048

BASE64_VALID_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_TRAILING_PUNCT = ".,;]}》】），。"


# ── infohash 归一化 ──────────────────────


def normalize_infohash(value: str) -> Optional[str]:
    """把一个 infohash 统一成 40 位大写 hex（实现见 ``utils.infohash``）。"""
    return _normalize_infohash(value)


# ── 核心解析函数 ──────────────────────────


def parse_magnet(raw_raw: str) -> Optional[dict]:
    """将单个磁力链接字符串解析为结构化数据。"""
    raw = _clean_raw_magnet(raw_raw)
    if not raw:
        return None
    btih = _extract_btih(raw)
    if btih is None:
        # 兼容百分号编码的整条 magnet 链接（例如 magnet%3A%3Fxt%3D...）
        decoded_raw = urllib.parse.unquote(raw)
        if decoded_raw != raw:
            btih = _extract_btih(decoded_raw)
            if btih is not None:
                raw = decoded_raw
    if btih is None:
        return None

    dn_raw = _query_param(raw, "dn")
    name = dn_raw if dn_raw else f"Unknown_{btih[:8]}"
    size = _query_param(raw, "xl") or _query_param(raw, "size") or None

    return {
        "hash": btih,
        "name": name,
        "magnet": raw,
        "size": size,
        "has_dn": bool(dn_raw),
    }


def _query_param(raw: str, key: str) -> str:
    """从磁力链接的 query 里按 RFC 3986 取一个参数；值里的 + 保持原样。"""
    try:
        query = urllib.parse.urlsplit(raw).query
    except ValueError:
        query = raw.partition("?")[2]
    for pair in query.split("&"):
        if not pair:
            continue
        name, sep, value = pair.partition("=")
        if sep and urllib.parse.unquote(name).strip().lower() == key:
            return urllib.parse.unquote(value)
    return ""


def _decode_json_escapes(raw: str) -> str:
    """精准还原 JSON 字符串中的 \\u0026 / \\u003d / \\/ 转义。"""
    if "\\" not in raw:
        return raw
    return (
        raw.replace("\\u0026", "&")
        .replace("\\U0026", "&")
        .replace("\\u003d", "=")
        .replace("\\u003D", "=")
        .replace("\\u0025", "%")
        .replace("\\/", "/")
    )


def _strip_unbalanced_trailing_paren(token: str) -> str:
    """仅剥离尾端不配对的右括号（保留 Movie.(2024).2160p 中配对括号）。"""
    while token.endswith(")") and token.count(")") > token.count("("):
        token = token[:-1]
    return token


def _clean_raw_magnet(raw: str) -> str:
    cleaned = _decode_json_escapes(html.unescape(raw.strip())).strip("'\" \t\r\n")
    cleaned = cleaned.rstrip(_TRAILING_PUNCT)
    cleaned = _strip_unbalanced_trailing_paren(cleaned)
    return cleaned


def _iter_base64_candidates(text: str):
    seen: Set[str] = set()
    for match in BASE64_MAGNET_RE.finditer(text):
        candidate = match.group()
        if BASE64_MIN_LENGTH <= len(candidate) <= BASE64_MAX_LENGTH and candidate not in seen:
            seen.add(candidate)
            yield candidate


def _decode_candidate(candidate: str) -> str | None:
    if not BASE64_VALID_RE.match(candidate):
        return None
    try:
        missing_padding = len(candidate) % 4
        if missing_padding:
            candidate += "=" * (4 - missing_padding)
        decoded_bytes = base64.b64decode(candidate)
    except (binascii.Error, ValueError):
        log.debug("Base64 解码失败 (非磁力内容)")
        return None
    decoded = _decode_base64_text(decoded_bytes)
    if not decoded or len(decoded) < 10:
        return None
    return _magnet_from_decoded_text(decoded)


def _decode_base64_text(decoded_bytes: bytes) -> str:
    try:
        return decoded_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        log.debug("Base64 内容包含非法 UTF-8 字节，使用替换符保留位置: %s", e)
        return decoded_bytes.decode("utf-8", errors="replace")


def _magnet_from_decoded_text(decoded: str) -> str | None:
    decoded_lower = decoded.lower()
    if "magnet:" not in decoded_lower and "btih:" not in decoded_lower:
        return None
    for match in _CANDIDATE_MAGNET_RE.finditer(decoded):
        cleaned = _clean_raw_magnet(match.group())
        if _extract_btih(cleaned) is not None:
            return cleaned
    hash_match = BTIH_PATTERN_RE.search(decoded)
    if hash_match:
        normalized = normalize_infohash(hash_match.group(1))
        if normalized:
            return f"magnet:?xt=urn:btih:{normalized}"
    return None


def try_decode_base64(text: str) -> List[str]:
    """尝试从文本中解码 Base64 编码的磁力链接。"""
    results: List[str] = []
    seen: Set[str] = set()
    for candidate in _iter_base64_candidates(text):
        decoded = _decode_candidate(candidate)
        if decoded and decoded not in seen:
            seen.add(decoded)
            results.append(decoded)
    return results


def _iter_dom_candidates(raw_html: str) -> Iterable[str]:
    """若输入包含 HTML 标签，使用 scrapling.Selector 精准提取 href/data-* 属性，避免全页拷贝。"""
    if "<" not in raw_html or ">" not in raw_html:
        return
    try:
        selector = Selector(raw_html)
    except Exception:
        return
    for href in selector.css("a::attr(href)").getall():
        if href and "magnet:" in href.lower():
            yield str(href)
    for attr_name in ("data-magnet", "data-clipboard-text", "data-url", "value"):
        for val in selector.css(f"[{attr_name}]::attr({attr_name})").getall():
            if val and "magnet:" in val.lower():
                yield str(val)


def extract_from_text(text: str) -> List[dict]:
    """从文本或 HTML 中提取所有磁力链接（主入口函数）。"""
    if not text:
        return []
    items: List[dict] = []
    seen: Set[str] = set()

    # 1. 结构化 HTML 属性优先（保留完整带空格/括号的 href 与 data-magnet）
    for raw in _iter_dom_candidates(text):
        _append_unique_magnet(items, seen, raw)

    # 2. 原始文本 + HTML 反转义（不再整页盲目 unquote 破坏 dn/已编码分隔符）
    for raw in _iter_magnet_candidates(text):
        _append_unique_magnet(items, seen, raw)

    return items


def _iter_magnet_candidates(text: str) -> Iterable[str]:
    # 2a. JSON/引号包裹的磁力（支持 \u0026 与文件名内空格）
    for match in JSON_MAGNET_RE.finditer(text):
        raw = match.group(1) or match.group(2)
        if raw:
            yield raw

    # 2b. 原始文本与 html.unescape 扫描宽候选
    sources = [text]
    unescaped = html.unescape(text)
    if unescaped != text:
        sources.append(unescaped)

    for source in sources:
        for match in _CANDIDATE_MAGNET_RE.finditer(source):
            yield match.group()

    # 2c. 精准识别局部百分号编码的 magnet%3A%3F... 片段
    if "magnet%3a" in text.lower():
        for match in re.finditer(r"magnet%3a%3f[^\s'\"<>]+", text, re.IGNORECASE):
            yield urllib.parse.unquote(match.group())

    # 2d. Base64 编码的磁力链接
    yield from try_decode_base64(text)


def _append_unique_magnet(items: List[dict], seen: Set[str], raw: str) -> None:
    item = parse_magnet(raw)
    if item and item["hash"] not in seen:
        seen.add(item["hash"])
        items.append(item)
