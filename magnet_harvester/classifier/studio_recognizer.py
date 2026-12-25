"""
StudioRecognizer — 从标题中提取工作室/厂牌名作为分类。

支持的标题格式:
  StudioName 24 05 20 PerformerNames ...
  StudioName.24.05.20.PerformerNames ...
  [Tag] StudioName 24 05 20 PerformerNames ...
  X-Art 24 01 10 Title XXX 2160p ...
"""

from __future__ import annotations

import re
from typing import Optional

from magnet_harvester.classifier.limits import clip_name

# 已知工作室 → 规范分类名映射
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

## 匹配模式：
## 只有 "StudioName + 日期 (YY MM DD)" 格式才触发
## 例如: SexArt 24 05 20  /  SexArt.24.05.20.  /  X-Art 24-05-20
## 量词都带上界：`(?:...[A-Za-z0-9]+)*?` 这种惰性嵌套在没有日期的长串上
## 每换一个起点都要扫到结尾（8KB ≈ 1.1 秒、64KB ≈ 71 秒）。厂牌名不会超过
## 8 个词、每词 64 字符，封顶后匹配耗时只与长度线性相关。
_STUDIO_WITH_DATE = re.compile(
    r"(?:^\[[^\]]+\]\s*)?"  ## 可选: [Tag] 前缀
    r"([A-Za-z0-9]{1,64}(?:[\s.\-][A-Za-z0-9]{1,64}){0,7}?)"  ## 工作室名 (含连字符/点)
    r"[\s.]"  ## 分隔符
    r"(?<!\d)\b\d{2}[\s.\-]\d{2}[\s.\-]\d{2}\b"  ## 日期 YY MM DD（\b 防 2022.2160p 中 20.22.21；(?<!\d) 防四位年份内嵌匹配）
    r"(?:[\s.]|$)",  ## 日期后边界
    re.IGNORECASE,
)

# 未知厂牌时，若日期段后紧跟发布/编码标记（如 2160p、REPACK），
# 说明是「片名 + 两位发行日期」（Avatar.24.05.20.2160p），而非「厂牌 + 日期」。
_RELEASE_MARKER_RE = re.compile(
    r"^(?:2160p|4k|1080p|720p|480p|repack|proper|remux|blu-?ray|bdrip|"
    r"web-?dl|webrip|hdrip|dvdrip|hdr|x26[45]|h26[45]|hevc|avc|aac|flac|mp4|mkv)\b",
    re.IGNORECASE,
)


def extract_studio(name: str) -> Optional[str]:
    """从文件名提取工作室名称。

    已知厂牌（KNOWN_STUDIOS）返回规范名；未收录的厂牌做智能大小写后
    同样作为分类返回，避免同类内容因白名单覆盖不全而一半归厂牌、
    一半落「其他」。纯数字或过短的前缀视为误匹配（如 "1917 19 12 25"）。
    """
    if not isinstance(name, str):
        return None
    # 清理常见噪音前缀；超长输入在这里就截断（规则上界之外的部分不参与判类）
    cleaned = clip_name(name.strip())

    # 尝试日期模式匹配
    m = _STUDIO_WITH_DATE.search(cleaned)
    if m:
        raw = m.group(1).strip().rstrip(".")
        normalized = normalize_known_studio(raw)
        if normalized:
            return normalized
        # 未知厂牌：排除纯数字/过短前缀的误匹配
        if len(raw) >= 3 and not raw.isdigit():
            # 日期后紧跟发布/编码标记 → 普通片名 + 两位发行日期，而非厂牌 + 日期
            if _RELEASE_MARKER_RE.match(cleaned[m.end() :]):
                return None
            return normalize_studio(raw)

    return None


def normalize_known_studio(raw: str) -> Optional[str]:
    key = raw.lower().replace(" ", "").replace(".", "").replace("-", "")
    return KNOWN_STUDIOS.get(key)


def normalize_studio(raw: str) -> str:
    """标准化工作室名称为分类友好的格式。"""
    # 清理首尾标点
    raw = raw.strip(" .-_[]()")
    if not raw:
        return raw

    key = raw.lower().replace(" ", "").replace(".", "").replace("-", "")
    if key in KNOWN_STUDIOS:
        return KNOWN_STUDIOS[key]

    # 智能大小写：已知单词保持
    result = raw[0].upper() + raw[1:] if len(raw) > 1 else raw.upper()
    return result


def recognize(name: str) -> Optional[dict]:
    """识别工作室并返回分类信息。"""
    studio = extract_studio(name)
    if not studio:
        return None
    return {
        "category": studio,
        "confidence": "high",
        "reason": "studio_rule",
        "save_path": studio,
    }
