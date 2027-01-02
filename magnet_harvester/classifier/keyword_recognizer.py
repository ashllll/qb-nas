"""
KeywordCategoryRecognizer — generic keyword-based category hints.

使用 Pydantic StrictStr + min_length=1 校验关键词 JSON 规则条目，
杜绝空串关键词命中全站以及非字符串类型触发编译/匹配崩溃。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError, field_validator

from magnet_harvester.classifier.limits import clip_name
from magnet_harvester.paths import APP_ROOT

log = logging.getLogger(__name__)

CONFIG_DIR = APP_ROOT / "config"
KEYWORD_FILE = CONFIG_DIR / "category_keywords.json"
KEYWORD_BOUNDARY_CHARS = r". _\[\]\(\)\-"


class _KeywordRuleEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    keyword: StrictStr
    category: StrictStr
    save_path: Optional[StrictStr] = None

    @field_validator("keyword", "category")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("keyword 和 category 不能为空白字符串")
        return stripped

    @field_validator("save_path")
    @classmethod
    def _clean_save_path(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


def _validate_keyword_entries(raw_keywords: object) -> Optional[List[Dict[str, str]]]:
    if not isinstance(raw_keywords, list):
        log.error("分类关键词配置中 'keywords' 应为数组")
        return None
    valid: List[Dict[str, str]] = []
    for i, entry in enumerate(raw_keywords):
        if not isinstance(entry, dict):
            log.warning("分类关键词第 %d 条不是对象，已跳过", i)
            continue
        try:
            parsed = _KeywordRuleEntry.model_validate(entry)
        except ValidationError as exc:
            log.warning("分类关键词第 %d 条校验失败，已跳过: %s", i, exc.errors()[0].get("msg"))
            continue
        rule_dict: Dict[str, str] = {
            "keyword": parsed.keyword,
            "category": parsed.category,
        }
        if parsed.save_path is not None:
            rule_dict["save_path"] = parsed.save_path
        valid.append(rule_dict)
    return valid


def _load_keywords(rules_file: Path = KEYWORD_FILE) -> Optional[List[Dict[str, str]]]:
    """读取关键词配置；配置缺失或解析失败返回 None（区别于合法的空列表）。"""
    try:
        if rules_file.exists():
            with open(rules_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, dict):
                    log.error("分类关键词配置文件格式错误：应为 JSON 对象")
                    return None
                if "keywords" not in data:
                    log.error("分类关键词配置缺少 'keywords' 字段")
                    return None
                return _validate_keyword_entries(data["keywords"])
        log.warning(f"分类关键词配置文件不存在: {rules_file}")
        return None
    except Exception as e:
        log.error(f"加载分类关键词配置失败: {e}")
        return None


def _compile_keyword_patterns(
    keywords: List[Dict[str, str]],
) -> List[tuple[re.Pattern, Dict[str, str]]]:
    patterns: List[tuple[re.Pattern, Dict[str, str]]] = []
    for rule in keywords:
        kw = rule.get("keyword")
        cat = rule.get("category")
        if not isinstance(kw, str) or not kw.strip() or not isinstance(cat, str) or not cat.strip():
            continue
        keyword = re.escape(kw.strip())
        pattern = re.compile(
            rf"(?:^|[{KEYWORD_BOUNDARY_CHARS}])(?:{keyword})(?:$|[{KEYWORD_BOUNDARY_CHARS}])",
            re.IGNORECASE,
        )
        patterns.append((pattern, rule))
    return patterns


def _rule_result(rule: Dict[str, str]) -> Dict[str, str]:
    category = rule["category"]
    return {
        "category": category,
        "save_path": rule.get("save_path", category),
        "keyword": rule["keyword"],
    }


class KeywordCategoryRecognizer:
    """Recognizes category hints from configured filename keywords."""

    def __init__(self, rules_file: Path = KEYWORD_FILE):
        self._rules_file = rules_file
        self._lock = threading.RLock()
        self._keywords: List[Dict[str, str]] = []
        self._patterns: List[tuple[re.Pattern, Dict[str, str]]] = []
        self._reset()

    def prepare_reload(
        self,
    ) -> Optional[tuple[List[Dict[str, str]], List[tuple[re.Pattern, Dict[str, str]]]]]:
        keywords = _load_keywords(self._rules_file)
        if keywords is None:
            return None
        patterns = _compile_keyword_patterns(keywords)
        return keywords, patterns

    def commit_reload(
        self, snapshot: tuple[List[Dict[str, str]], List[tuple[re.Pattern, Dict[str, str]]]]
    ) -> None:
        keywords, patterns = snapshot
        with self._lock:
            self._keywords = keywords
            self._patterns = patterns

    def _reset(self) -> bool:
        snapshot = self.prepare_reload()
        if snapshot is None:
            return False
        self.commit_reload(snapshot)
        return True

    def recognize(self, name: str) -> Optional[Dict[str, str]]:
        if not isinstance(name, str):
            return None
        safe_name = clip_name(name)
        with self._lock:
            patterns = self._patterns
        for pattern, rule in patterns:
            if pattern.search(safe_name):
                return _rule_result(rule)
        return None

    def reload(self) -> bool:
        return self._reset()

    @classmethod
    def from_keywords(cls, keywords: List[Dict[str, str]]) -> "KeywordCategoryRecognizer":
        """Create a recognizer from inline keyword rules (no JSON file needed)."""
        validated = _validate_keyword_entries(keywords) or []
        instance = cls.__new__(cls)
        instance._rules_file = KEYWORD_FILE
        instance._lock = threading.RLock()
        instance._keywords = validated
        instance._patterns = _compile_keyword_patterns(validated)
        return instance
