"""
LocalClassifier — 纯本地规则分类器，零外部依赖

使用 ClassificationRule 链：KeywordRule → StudioRule → FallbackRule。
缓存基于 cachetools.LRUCache(8192) 并以 (generation, clipped_name) 为键，
规则重载或清理缓存时递增 generation，彻底杜绝多线程旧结果回写中毒。
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable, List

from cachetools import LRUCache

from magnet_harvester.classifier.fallback import classify_local_with_meta
from magnet_harvester.classifier.limits import clip_name
from magnet_harvester.classifier.rule import (
    ClassificationResult,
    ClassificationRule,
    FallbackRule,
    KeywordRule,
    StudioRule,
)
from magnet_harvester.classifier.studio_recognizer import normalize_known_studio

log = logging.getLogger(__name__)

# 小批量本地纯正则耗时 <0.5ms，直接事件循环执行避免 asyncio.to_thread 线程唤醒开销
_THREAD_OFFLOAD_THRESHOLD = 32
_XXX_MARKER_RE = re.compile(r"(?<![A-Za-z0-9])xxx(?![A-Za-z0-9])", re.IGNORECASE)


class LocalClassificationEngine:
    """Classifies names through the configured local rule chain with generation-safe LRUCache."""

    CACHE_MAX_SIZE = 8192

    def __init__(
        self,
        rule_chain: List[ClassificationRule] | None = None,
        keyword_rules_file: Path | None = None,
        cache_enabled: bool = True,
    ):
        self._rule_chain = (
            rule_chain
            if rule_chain is not None
            else [
                KeywordRule(rules_file=keyword_rules_file),
                StudioRule(),
                FallbackRule(),
            ]
        )
        self._cache_enabled = cache_enabled
        self._cache: LRUCache[tuple[int, str], dict] = LRUCache(maxsize=self.CACHE_MAX_SIZE)
        self._generation = 0
        self._cache_hits = 0
        self._cache_misses = 0
        self._lock = threading.RLock()
        self._cache_lock = self._lock

    def classify_name(self, name: str) -> dict:
        """分类单个名称：类型校验 + clip_name + 代际号安全 LRUCache。"""
        safe_name = clip_name(name if isinstance(name, str) else str(name or ""))
        with self._lock:
            gen = self._generation
            if self._cache_enabled:
                cached = self._cache.get((gen, safe_name))
                if cached is not None:
                    self._cache_hits += 1
                    return cached.copy()
                self._cache_misses += 1

        result = self._classify_clipped(safe_name)
        if self._cache_enabled:
            with self._lock:
                if self._generation == gen:
                    self._cache[(gen, safe_name)] = result.copy()
        return result

    def _classify_uncached(self, name: str) -> dict:
        safe_name = clip_name(name if isinstance(name, str) else str(name or ""))
        return self._classify_clipped(safe_name)

    def _classify_clipped(self, safe_name: str) -> dict:
        pending_unknown_studio: ClassificationResult | None = None
        for rule in self._rule_chain:
            try:
                result = rule.apply(safe_name)
            except Exception:
                log.exception(
                    "规则 %s 处理名称 '%s' 时出错，已跳过", type(rule).__name__, safe_name
                )
                continue
            if result is None:
                continue
            if (
                isinstance(rule, StudioRule)
                and normalize_known_studio(result.category) is None
                and _XXX_MARKER_RE.search(safe_name) is None
            ):
                pending_unknown_studio = result
                continue
            if pending_unknown_studio is not None and result.category == "其他":
                if isinstance(rule, FallbackRule):
                    _, matched = classify_local_with_meta(safe_name)
                    if not matched:
                        result = pending_unknown_studio
                else:
                    result = pending_unknown_studio
            return {
                "category": result.category,
                "confidence": result.confidence,
                "reason": result.reason,
                "save_path": result.save_path,
            }
        if pending_unknown_studio is not None:
            return {
                "category": pending_unknown_studio.category,
                "confidence": pending_unknown_studio.confidence,
                "reason": pending_unknown_studio.reason,
                "save_path": pending_unknown_studio.save_path,
            }
        return {"category": "其他", "confidence": "low", "reason": "no_match", "save_path": "其他"}

    def get_cache_stats(self) -> dict:
        with self._lock:
            size = len(self._cache)
            hits = self._cache_hits
            misses = self._cache_misses
        total = hits + misses
        return {
            "cache": {
                "size": size,
                "hits": hits,
                "misses": misses,
                "hit_rate_percent": round(100.0 * hits / total, 1) if total else 0.0,
            }
        }

    def clear_cache(self) -> None:
        with self._lock:
            self._generation += 1
            self._cache.clear()
            self._cache_hits = 0
            self._cache_misses = 0

    def reload_rules(self) -> dict:
        reloaded = 0
        failed: List[str] = []
        staged_commits: list[tuple[Any, Any]] = []
        direct_reload_rules: list[tuple[Any, Callable[[], bool]]] = []

        for rule in self._rule_chain:
            if not getattr(rule, "reloadable", True):
                continue
            recognizer = getattr(rule, "_recognizer", None)
            prepare_fn = getattr(recognizer, "prepare_reload", None)
            commit_fn = getattr(recognizer, "commit_reload", None)
            if callable(prepare_fn) and callable(commit_fn):
                snapshot = prepare_fn()
                if snapshot is None:
                    failed.append(type(rule).__name__)
                else:
                    staged_commits.append((commit_fn, snapshot))
                continue
            reload_rule = getattr(rule, "reload", None)
            if reload_rule is not None:
                direct_reload_rules.append((rule, reload_rule))

        with self._lock:
            for commit_fn, snapshot in staged_commits:
                commit_fn(snapshot)
                reloaded += 1
            for rule, reload_rule in direct_reload_rules:
                if reload_rule():
                    reloaded += 1
                else:
                    failed.append(type(rule).__name__)
            if reloaded:
                self._generation += 1
                self._cache.clear()
                self._cache_hits = 0
                self._cache_misses = 0
        return {"rules_reloaded": reloaded, "failed_rules": failed}


class LocalClassifier:
    """ClassifyPhase adapter for the local rule engine."""

    def __init__(
        self,
        rule_chain: List[ClassificationRule] | None = None,
        engine: LocalClassificationEngine | None = None,
        keyword_rules_file: Path | None = None,
    ):
        self.usage = _NullUsageStats()
        self._ok = True
        self._engine = engine or LocalClassificationEngine(
            rule_chain=rule_chain,
            keyword_rules_file=keyword_rules_file,
        )

    def _classify_batch_sync(self, items: list[dict]) -> list[tuple[int, dict]]:
        classify = self._engine.classify_name
        return [(item.get("index", -1), classify(item.get("name", ""))) for item in items]

    async def classify_stream_batch(
        self,
        items: list[dict],
        on_result: Callable[[int, dict], None] | None = None,
    ) -> list[dict]:
        """流式批量分类：小批量免线程切换直接跑，大批量下沉工作线程避免阻塞事件循环。"""
        if not items:
            return []
        if len(items) < _THREAD_OFFLOAD_THRESHOLD:
            classified = self._classify_batch_sync(items)
        else:
            classified = await asyncio.to_thread(self._classify_batch_sync, items)
        results: list[dict] = []
        for idx, result in classified:
            results.append(result)
            if on_result and idx >= 0:
                on_result(idx, result)
        return results

    def classify_one(self, name: str) -> dict:
        return self._engine.classify_name(name)

    def reload_rules(self) -> dict:
        engine_result = self._engine.reload_rules()
        if engine_result["failed_rules"]:
            return {"status": "failed", **engine_result}
        return {"status": "reloaded", "rules_reloaded": engine_result["rules_reloaded"]}

    def get_cache_stats(self) -> dict:
        return self._engine.get_cache_stats()

    def clear_cache(self) -> None:
        self._engine.clear_cache()

    async def ping(self) -> bool:
        return True


class _NullUsageStats:
    input_tokens: int = 0
    output_tokens: int = 0
    api_calls: int = 0
    errors: int = 0

    def as_dict(self) -> dict:
        return {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "api_calls": 0,
            "errors": 0,
            "elapsed_sec": 0.0,
            "estimated_cost_cny": 0.0,
        }
