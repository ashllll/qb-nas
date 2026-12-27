"""
MagnetParser — 高速单遍磁力链接解析与提取工具

零整页 DOM 构树、零全页拷贝：
- 先以 C 级字面量/锚定正则快速预检（无磁力页直接 O(N) 毫秒返回）
- 命中 ``magnet:?`` 时单遍识别引号/HTML 属性/JSON 转义/原始裸链，去重前置，单次 ``urlsplit`` 提取参数
- 兼容 ``dn``/``tr`` 在 ``xt`` 之前、文件名含配对括号、JSON ``\\u0026``、HTML 实体、百分号编码及 Base64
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

from magnet_harvester.utils.infohash import extract_btih as _extract_btih
from magnet_harvester.utils.infohash import normalize_infohash as _normalize_infohash

log = logging.getLogger(__name__)

# ── 正则表达式（保留对外导出常量契约）──────────────────

BTIH_VALUE_PATTERN = r"(?:[a-fA-F0-9]{40}|[a-zA-Z2-7]{32})"

MAGNET_RE = re.compile(
    rf'magnet:\?xt=urn:btih:{BTIH_VALUE_PATTERN}(?![a-zA-Z0-9])(?:[^\s\'"<>\)]+)?',
    re.IGNORECASE,
)

_CANDIDATE_MAGNET_RE = re.compile(r"""magnet:\?[^\s'"<>]+""", re.IGNORECASE)
_PCT_MAGNET_RE = re.compile(r"magnet%3a%3f[^\s'\"<>]+", re.IGNORECASE)
_ENTITY_MAGNET_RE = re.compile(r"magnet(?:&#0*(?:58|x3a);|:)(?:&#0*(?:63|x3f);|\?)", re.IGNORECASE)
_FAST_PRECHECK_RE = re.compile(r"magnet(?::\?|%3a%3f|&#0*(?:58|x3a);)", re.IGNORECASE | re.ASCII)

HASH_RE = re.compile(rf"btih:({BTIH_VALUE_PATTERN})(?![a-zA-Z0-9])", re.IGNORECASE)
BASE64_MAGNET_RE = re.compile(r"bWFnbmV0[A-Za-z0-9+/]{10,2040}={0,2}")
JSON_MAGNET_RE = re.compile(
    r'"(magnet:\?[^"\\]*(?:\\.[^"\\]*)*)"|\'(magnet:\?[^\'\\]*(?:\\.[^\'\\]*)*)\'',
    re.IGNORECASE,
)
BTIH_PATTERN_RE = HASH_RE

BASE64_MIN_LENGTH = 20
BASE64_MAX_LENGTH = 2048
BASE64_VALID_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_TRAILING_PUNCT = ".,;]}》】），。"
_MAX_QUOTED_SCAN = 8192


def normalize_infohash(value: str) -> Optional[str]:
    """把一个 infohash 统一成 40 位大写 hex（实现见 ``utils.infohash``）。"""
    return _normalize_infohash(value)


def _decode_json_escapes(raw: str) -> str:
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
    while token.endswith(")") and token.count(")") > token.count("("):
        token = token[:-1]
    return token


def _clean_raw_magnet(raw: str) -> str:
    s = raw.strip()
    if "&" in s and ";" in s:
        s = html.unescape(s)
    if "\\" in s:
        s = _decode_json_escapes(s)
    s = s.strip("'\" \t\r\n").rstrip(_TRAILING_PUNCT)
    return _strip_unbalanced_trailing_paren(s)


def parse_magnet(raw_raw: str) -> Optional[dict]:
    """将单个磁力链接字符串解析为结构化数据（直接切分 query，避免 urlsplit 开销）。"""
    raw = _clean_raw_magnet(raw_raw)
    if not raw:
        return None
    btih = _extract_btih(raw)
    if btih is None and "%" in raw:
        decoded_raw = urllib.parse.unquote(raw)
        if decoded_raw != raw:
            btih = _extract_btih(decoded_raw)
            if btih is not None:
                raw = decoded_raw
    if btih is None:
        return None

    q_idx = raw.find("?")
    query = raw[q_idx + 1 :] if q_idx >= 0 else ""
    if "#" in query:
        query = query.partition("#")[0]

    dn_raw = ""
    xl_val = ""
    size_val = ""
    for pair in query.split("&"):
        if not pair:
            continue
        k, sep, v = pair.partition("=")
        if not sep:
            continue
        key = (urllib.parse.unquote(k) if "%" in k else k).strip().lower()
        if key == "dn" and not dn_raw:
            dn_raw = urllib.parse.unquote(v) if "%" in v else v
        elif key == "xl" and not xl_val:
            xl_val = urllib.parse.unquote(v) if "%" in v else v
        elif key == "size" and not size_val:
            size_val = urllib.parse.unquote(v) if "%" in v else v

    return {
        "hash": btih,
        "name": dn_raw if dn_raw else f"Unknown_{btih[:8]}",
        "magnet": raw,
        "size": xl_val or size_val or None,
        "has_dn": bool(dn_raw),
    }


def _iter_base64_candidates(text: str):
    if "bWFnbmV0" not in text:
        return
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
        missing = len(candidate) % 4
        if missing:
            candidate += "=" * (4 - missing)
        decoded_bytes = base64.b64decode(candidate)
    except (binascii.Error, ValueError):
        return None
    try:
        decoded = decoded_bytes.decode("utf-8")
    except UnicodeDecodeError:
        decoded = decoded_bytes.decode("utf-8", errors="replace")
    if len(decoded) < 10:
        return None
    low = decoded.lower()
    if "magnet:" not in low and "btih:" not in low:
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


def _extract_quoted_at(text: str, start: int) -> str | None:
    """若 ``magnet:?`` 紧跟开引号（HTML 属性或 JSON 字符串），用 C 级 str.find 定位闭合引号。"""
    i = start - 1
    while i >= 0 and text[i] in " \t":
        i -= 1
    if i < 0 or text[i] not in "\"'":
        return None
    # 开引号前必须是属性赋值/分隔符/空白/文本起点，避免把前一个闭合引号误当开引号
    if i > 0 and text[i - 1] not in "=:[(, \t\r\n":
        return None
    quote = text[i]
    end_limit = min(len(text), start + _MAX_QUOTED_SCAN)
    pos = start
    while pos < end_limit:
        q_pos = text.find(quote, pos, end_limit)
        if q_pos == -1:
            return None
        # 跳过被奇数个反斜杠转义的引号（JSON 字符串场景）
        bs = q_pos - 1
        while bs >= start and text[bs] == "\\":
            bs -= 1
        if (q_pos - 1 - bs) % 2 == 1:
            pos = q_pos + 1
            continue
        candidate = text[start:q_pos]
        if "\n" in candidate or "\r" in candidate or "<" in candidate or ">" in candidate:
            return None
        return candidate
    return None


def _iter_magnet_candidates(text: str) -> Iterable[str]:
    """单遍 C 级扫描全部磁力候选（覆盖 HTML 属性、JSON 字符串、裸文本、实体/百分号编码与 Base64）。"""
    n = len(text)
    for match in _CANDIDATE_MAGNET_RE.finditer(text):
        start = match.start()
        if start > 0 and text[start - 1] in "\"' \t":
            quoted = _extract_quoted_at(text, start)
            if quoted and (
                _extract_btih(quoted) is not None
                or (
                    ("\\" in quoted or "&" in quoted)
                    and _extract_btih(_clean_raw_magnet(quoted)) is not None
                )
            ):
                yield quoted
                continue
        yield match.group()

    if "&#" in text:
        for match in _ENTITY_MAGNET_RE.finditer(text):
            start = match.start()
            raw_window = text[start : min(n, start + 4096)]
            unescaped = html.unescape(raw_window)
            prefix = text[max(0, start - 2) : start]
            quoted = None
            if prefix and prefix[-1] in "\"' \t":
                quoted = _extract_quoted_at(prefix + unescaped, len(prefix))
            if quoted and _extract_btih(_clean_raw_magnet(quoted)):
                yield quoted
                continue
            m = _CANDIDATE_MAGNET_RE.match(unescaped)
            if m:
                yield m.group()

    if "%3" in text:
        for match in _PCT_MAGNET_RE.finditer(text):
            yield urllib.parse.unquote(match.group())

    if "bWFnbmV0" in text:
        yield from try_decode_base64(text)


def extract_from_text(text: str) -> List[dict]:
    """从文本或 HTML 中提取所有去重后的磁力链接（主入口）；同哈希优先保留带 dn/size 的完整版本。"""
    if not text:
        return []
    if "magnet:?" not in text and "bWFnbmV0" not in text and _FAST_PRECHECK_RE.search(text) is None:
        return []
    items: List[dict] = []
    seen_by_hash: dict[str, int] = {}
    seen_raw: Set[str] = set()
    for raw in _iter_magnet_candidates(text):
        if raw in seen_raw:
            continue
        seen_raw.add(raw)
        item = parse_magnet(raw)
        if not item:
            continue
        h = item["hash"]
        idx = seen_by_hash.get(h)
        if idx is None:
            seen_by_hash[h] = len(items)
            items.append(item)
        else:
            existing = items[idx]
            if item["has_dn"] and not existing["has_dn"]:
                if not item["size"] and existing["size"]:
                    item["size"] = existing["size"]
                items[idx] = item
            elif item["size"] and not existing["size"]:
                existing["size"] = item["size"]
    return items
