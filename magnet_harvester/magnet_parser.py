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
_PCT_MAGNET_RE = re.compile(r"magnet%3a%3f[^&'\"<>\s]+", re.IGNORECASE)
_ENTITY_MAGNET_RE = re.compile(
    r"magnet(?:\s*&#0*(?:58|x3a);|:\s*)(?:&#0*(?:63|x3f);|\?)", re.IGNORECASE
)
_FAST_PRECHECK_RE = re.compile(
    r"magnet(?::\?|%3a%3f|\s*&#0*(?:58|x3a);|:\s*&#0*(?:63|x3f);)",
    re.IGNORECASE | re.ASCII,
)
_EMBEDDED_QUOTE_TAIL_RE = re.compile(
    r"""(?:&quot;|&#0*34;|&#x0*22;|&apos;|&#0*39;|&#x0*27;|\\["'])(?=[,}\]>;]|$)""",
    re.IGNORECASE,
)
_FOLLOWING_MAGNET_PARAM_RE = re.compile(
    r"""(?:&(?:amp;)?|\\u0026)(?:xt|dn|tr|xl|kt|ws|as|xs|mt)=""",
    re.IGNORECASE,
)
_NEW_CONTAINER_OR_MAGNET_RE = re.compile(r"""magnet:|[\}\]]""", re.IGNORECASE)
_MAGNET_COLON_SPACE_RE = re.compile(r"^magnet\s*:\s*\?", re.IGNORECASE)
_4K_MARKERS = ("2160p", "4k", "uhd")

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
        .replace('\\"', '"')
        .replace("\\'", "'")
    )


def _strip_embedded_quote_tail(s: str) -> str:
    """仅当引号实体/转义引号构成外层结构边界（紧跟 , } ] > ; 或行尾且后续非同条磁力参数）时截断。"""
    for match in _EMBEDDED_QUOTE_TAIL_RE.finditer(s):
        tail = s[match.end() :]
        if tail:
            param_m = _FOLLOWING_MAGNET_PARAM_RE.search(tail)
            if param_m is not None:
                boundary_m = _NEW_CONTAINER_OR_MAGNET_RE.search(tail, 0, param_m.start())
                if boundary_m is None:
                    continue
        return s[: match.start()].rstrip("\\")
    return s.rstrip("\\")


def _strip_unbalanced_trailing_paren(token: str) -> str:
    while token.endswith(")") and token.count(")") > token.count("("):
        token = token[:-1]
    return token


def _clean_raw_magnet(raw: str) -> str:
    s = raw.strip()
    if "&" in s or "\\" in s:
        s = _strip_embedded_quote_tail(s)
    if "&" in s and ";" in s:
        s = html.unescape(s)
    if "\\" in s:
        s = _decode_json_escapes(s)
    s = _MAGNET_COLON_SPACE_RE.sub("magnet:?", s)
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
            dn_raw = urllib.parse.unquote_plus(v) if ("%" in v or "+" in v) else v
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


def _decode_candidate(candidate: str) -> list[str]:
    if not BASE64_VALID_RE.match(candidate):
        return []
    try:
        missing = len(candidate) % 4
        if missing:
            candidate += "=" * (4 - missing)
        decoded_bytes = base64.b64decode(candidate)
    except (binascii.Error, ValueError):
        return []
    try:
        decoded = decoded_bytes.decode("utf-8")
    except UnicodeDecodeError:
        decoded = decoded_bytes.decode("utf-8", errors="replace")
    if len(decoded) < 10:
        return []
    low = decoded.lower()
    if "magnet:" not in low and "btih:" not in low:
        return []
    results: list[str] = []
    seen: set[str] = set()
    for match in _CANDIDATE_MAGNET_RE.finditer(decoded):
        cleaned = _clean_raw_magnet(match.group())
        if _extract_btih(cleaned) is not None and cleaned not in seen:
            seen.add(cleaned)
            results.append(cleaned)
    if results:
        return results
    for hash_match in BTIH_PATTERN_RE.finditer(decoded):
        normalized = normalize_infohash(hash_match.group(1))
        if normalized:
            uri = f"magnet:?xt=urn:btih:{normalized}"
            if uri not in seen:
                seen.add(uri)
                results.append(uri)
    return results


def try_decode_base64(text: str) -> List[str]:
    """尝试从文本中解码 Base64 编码的磁力链接。"""
    results: List[str] = []
    seen: Set[str] = set()
    for candidate in _iter_base64_candidates(text):
        for decoded in _decode_candidate(candidate):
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
            unescaped = _MAGNET_COLON_SPACE_RE.sub("magnet:?", html.unescape(raw_window))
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

    if "%3" in text or "%3" in text.lower():
        for match in _PCT_MAGNET_RE.finditer(text):
            yield urllib.parse.unquote(match.group())

    if "bWFnbmV0" in text:
        yield from try_decode_base64(text)


def _has_4k_marker(name: str) -> bool:
    low = (name or "").lower()
    return any(m in low for m in _4K_MARKERS)


def _is_placeholder_name(name: str, info_hash: str) -> bool:
    s = (name or "").strip()
    if not s:
        return True
    low = s.lower()
    if low == info_hash.lower() or low == f"unknown_{info_hash[:8].lower()}":
        return True
    norm = _normalize_infohash(s)
    return norm is not None and norm == info_hash


def _should_upgrade_name(existing: dict, candidate: dict) -> bool:
    if not candidate.get("has_dn"):
        return False
    new_name = str(candidate.get("name") or "").strip()
    if not new_name:
        return False
    h = existing["hash"]
    if not existing.get("has_dn"):
        return True
    old_name = str(existing.get("name") or "").strip()
    old_placeholder = _is_placeholder_name(old_name, h)
    new_placeholder = _is_placeholder_name(new_name, h)
    if old_placeholder and not new_placeholder:
        return True
    if new_placeholder:
        return False
    old_4k = _has_4k_marker(old_name)
    new_4k = _has_4k_marker(new_name)
    if new_4k and not old_4k:
        return True
    if old_4k and not new_4k:
        return False
    if len(new_name) > len(old_name) and old_name.lower() in new_name.lower():
        return True
    return False


def _extract_tracker_params(magnet: str) -> list[tuple[str, str]]:
    base = magnet.partition("#")[0]
    q_idx = base.find("?")
    if q_idx < 0:
        return []
    out: list[tuple[str, str]] = []
    for part in base[q_idx + 1 :].split("&"):
        if not part:
            continue
        k, sep, v = part.partition("=")
        if not sep or not v:
            continue
        key = (urllib.parse.unquote(k) if "%" in k else k).strip().lower()
        if key == "tr":
            out.append((urllib.parse.unquote(v), f"tr={v}"))
    return out


def _merge_magnet_trackers(base_magnet: str, donor_magnet: str) -> str:
    donor_trs = _extract_tracker_params(donor_magnet)
    if not donor_trs:
        return base_magnet
    existing_urls = {url for url, _ in _extract_tracker_params(base_magnet)}
    additions: list[str] = []
    for tr_url, raw_param in donor_trs:
        if not tr_url or tr_url in existing_urls:
            continue
        existing_urls.add(tr_url)
        additions.append(raw_param)
    if not additions:
        return base_magnet
    base, sep, fragment = base_magnet.partition("#")
    joiner = "" if base.endswith(("?", "&")) else "&"
    return base + joiner + "&".join(additions) + (sep + fragment)


def extract_from_text(text: str) -> List[dict]:
    """从文本或 HTML 中提取所有去重后的磁力链接（主入口）；同哈希自动升级完整标题并合并 tr=。"""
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
            if _should_upgrade_name(existing, item):
                existing["magnet"] = _merge_magnet_trackers(item["magnet"], existing["magnet"])
                existing["name"] = item["name"]
                existing["has_dn"] = item["has_dn"]
                if item["size"]:
                    existing["size"] = item["size"]
            else:
                existing["magnet"] = _merge_magnet_trackers(existing["magnet"], item["magnet"])
                if item["size"] and not existing["size"]:
                    existing["size"] = item["size"]
    return items
