"""
ClassificationRule — unified protocol for classifier priority chain.

Every classification rule returns Optional[ClassificationResult] with
a consistent shape: category, confidence, reason, save_path.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from magnet_harvester.classifier.fallback import classify_local
from magnet_harvester.classifier.keyword_recognizer import KeywordCategoryRecognizer
from magnet_harvester.classifier.studio_recognizer import recognize as studio_recognize


@dataclass
class ClassificationResult:
    """Consistent result shape across all classification rules."""

    category: str
    confidence: str
    reason: str
    save_path: str


@runtime_checkable
class ClassificationRule(Protocol):
    """Protocol for classification rules — returns None if no match."""

    def apply(self, name: str) -> ClassificationResult | None: ...


# ── Adapter wrappers ──────────────────────────


class KeywordRule:
    """Adapter: KeywordCategoryRecognizer → ClassificationRule."""

    def __init__(self, keywords: list[dict] | None = None, rules_file: Path | None = None):
        if keywords is not None:
            self._recognizer = KeywordCategoryRecognizer.from_keywords(keywords)
            self._reloadable = False
        elif rules_file is not None:
            self._recognizer = KeywordCategoryRecognizer(rules_file=rules_file)
            self._reloadable = True
        else:
            self._recognizer = KeywordCategoryRecognizer()
            self._reloadable = True

    def apply(self, name: str) -> ClassificationResult | None:
        result = self._recognizer.recognize(name)
        if result is None:
            return None
        return ClassificationResult(
            category=result["category"],
            confidence="high",
            reason="keyword_rule",
            save_path=result.get("save_path", result["category"]),
        )

    @property
    def reloadable(self) -> bool:
        return self._reloadable

    def reload(self) -> bool:
        if not self._reloadable:
            return False
        return self._recognizer.reload()


class StudioRule:
    """Adapter: studio_recognizer → ClassificationRule."""

    def apply(self, name: str) -> ClassificationResult | None:
        result = studio_recognize(name)
        if result is None:
            return None
        return ClassificationResult(
            category=result["category"],
            confidence=result["confidence"],
            reason=result["reason"],
            save_path=result["save_path"],
        )


class FallbackRule:
    """Always returns a result — last rule in the chain (复用了单次 lower + CJK 跳过快路径)。"""

    reloadable = False

    def __init__(self, reason: str = "local_rule"):
        self._reason = reason

    def reload(self) -> bool:
        return False

    def apply(self, name: str) -> ClassificationResult:
        category = classify_local(name)
        return ClassificationResult(
            category=category,
            confidence="low",
            reason=self._reason,
            save_path=category,
        )
