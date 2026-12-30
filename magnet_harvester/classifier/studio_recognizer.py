"""
StudioRecognizer — 从标题中提取工作室/厂牌名作为分类（带日期预检，消除无日期标题正则回溯）。
"""

from __future__ import annotations

import re
from typing import Optional

from magnet_harvester.classifier.limits import clip_name

KNOWN_STUDIOS: dict[str, str] = {
    "sexart": "SexArt",
    "metart": "MetArt",
    "xart": "X-Art",
    "x-art": "X-Art",
    "vixen": "Vixen",
    "blacked": "Blacked",
    "tushy": "Tushy",
    "deeper": "Deeper",
    "brazzers": "Brazzers",
    "naughtyamerica": "NaughtyAmerica",
    "realitykings": "RealityKings",
    "bangbros": "BangBros",
    "teamskeet": "TeamSkeet",
    "21sextury": "21Sextury",
    "digitalplayground": "DigitalPlayground",
    "elegantangel": "ElegantAngel",
    "evilangel": "EvilAngel",
    "julesjordan": "JulesJordan",
    "wicked": "Wicked",
    "babes": "Babes",
    "private": "Private",
    "dorcel": "Dorcel",
    "marcdorcel": "MarcDorcel",
    "legalporno": "LegalPorno",
    "joymii": "Joymii",
    "wowgirls": "WowGirls",
    "ultrafilms": "UltraFilms",
    "nubilefilms": "NubileFilms",
    "vivthomas": "VivThomas",
    "hegre": "Hegre",
    "femjoy": "Femjoy",
    "metflix": "Metflix",
}

# 必要条件预检：无合法 (20)?YY MM DD 日期段的 90%+ 标题直接跳过，消除无日期回溯
_DATE_SEGMENT_PATTERN = (
    r"(?<![A-Za-z0-9])"
    r"(?:20)?\d{2}[\s.\-_](?:0[1-9]|1[0-2])[\s.\-_](?:0[1-9]|[12]\d|3[01])"
    r"(?![A-Za-z0-9])"
)
_DATE_PRECHECK_RE = re.compile(_DATE_SEGMENT_PATTERN + r"(?:[\s.\-_]+|$)")

_STUDIO_WITH_DATE = re.compile(
    r"^(?:\[[^\]]+\]\s*)*"
    r"([A-Za-z0-9]{1,64}(?:[\s.\-_]+[A-Za-z0-9]{1,64}){0,7}?)"
    r"[\s.\-_]+" + _DATE_SEGMENT_PATTERN + r"(?:[\s.\-_]+|$)",
    re.IGNORECASE,
)

_RELEASE_MARKER_RE = re.compile(
    r"^(?:2160p|4k|1080p|720p|480p|uhd|repack|proper|remux|blu-?ray|bdrip|"
    r"web-?dl|webrip|hdrip|dvdrip|hdr|x26[45]|h26[45]|hevc|avc|aac|flac|mp4|mkv)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_STUDIO_KEY_STRIP_RE = re.compile(r"[\s.\-_]+")


def extract_studio(name: str) -> Optional[str]:
    """从文件名提取工作室名称。"""
    if not isinstance(name, str):
        return None
    cleaned = clip_name(name.strip())
    if _DATE_PRECHECK_RE.search(cleaned) is None:
        return None

    m = _STUDIO_WITH_DATE.match(cleaned)
    if not m:
        return None
    raw = m.group(1).strip(" .-_")
    normalized = normalize_known_studio(raw)
    if normalized:
        return normalized
    compact = _STUDIO_KEY_STRIP_RE.sub("", raw)
    if len(raw) >= 3 and compact and not compact.isdigit():
        if _RELEASE_MARKER_RE.match(cleaned[m.end() :]):
            return None
        return normalize_studio(raw)
    return None


def normalize_known_studio(raw: str) -> Optional[str]:
    key = _STUDIO_KEY_STRIP_RE.sub("", raw.lower())
    return KNOWN_STUDIOS.get(key)


def normalize_studio(raw: str) -> str:
    raw = raw.strip(" .-_[]()")
    if not raw:
        return raw
    key = _STUDIO_KEY_STRIP_RE.sub("", raw.lower())
    if key in KNOWN_STUDIOS:
        return KNOWN_STUDIOS[key]
    return raw[0].upper() + raw[1:] if len(raw) > 1 else raw.upper()


def recognize(name: str) -> Optional[dict]:
    studio = extract_studio(name)
    if not studio:
        return None
    return {
        "category": studio,
        "confidence": "high",
        "reason": "studio_rule",
        "save_path": studio,
    }
