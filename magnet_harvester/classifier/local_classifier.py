"""
LocalClassifier — 纯本地规则分类器，零外部依赖

使用 ClassificationRule 链：KeywordRule → StudioRule → FallbackRule。
缓存基于 cachetools.LRUCache 并以 (generation, clipped_name) 为键，
规则重载或清理缓存时递增 generation，彻底杜绝多线程旧结果回写中毒。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Callable, List

from cachetools import LRUCache

from magnet_harvester.classifier.limits import clip_name
from magnet_harvester.classifier.rule import (
    ClassificationRule,
    FallbackRule,
    KeywordRule,
    StudioRule,
)

log = logging.getLogger(__name__)


class LocalClassificationEngine:
    """Classifies names through the configured local rule chain with generation-safe LRUCache."""

    CACHE_MAX_SIZE = 1024

    def __init__(
        self,
        rule_chain: List[ClassificationRule] | None = None,
        keyword_rules_file: Path | None = None,
        cache_enabled: bool = True,
    ):
        if rule_chain is not None:
            self._rule_chain = rule_chain
        else:
            self._rule_chain = [
                KeywordRule(rules_file=keyword_rules_file),
                StudioRule(),
                FallbackRule(),
            ]
        self._cache_enabled = cache_enabled
        self._cache: LRUCache[tuple[int, str], dict] = LRUCache(maxsize=self.CACHE_MAX_SIZE)
        self._generation = 0
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_lock = threading.Lock()

    def classify_name(self, name: str) -> dict:
        """分类单个名称：类型校验 + clip_name + 代际号安全 LRUCache。"""
        safe_name = clip_name(name if isinstance(name, str) else str(name or ""))
        if self._cache_enabled:
            with self._cache_lock:
                gen = self._generation
                key = (gen, safe_name)
                cached = self._cache.get(key)
                if cached is not None:
                    self._cache_hits += 1
                    return dict(cached)
                self._cache_misses += 1
        else:
            gen = self._generation

        result = self._classify_uncached(safe_name)
        if self._cache_enabled:
            with self._cache_lock:
                # 仅当代际号未在分类计算期间变化时才回写缓存，彻底杜绝重载后旧线程回写中毒
                if self._generation == gen:
                    self._cache[(gen, safe_name)] = dict(result)
        return result

    def _classify_uncached(self, name: str) -> dict:
        """走完整规则链分类（不经过缓存）。"""
        safe_name = clip_name(name if isinstance(name, str) else str(name or ""))
        for rule in self._rule_chain:
            try:
                result = rule.apply(safe_name)
            except Exception:
                log.exception(
                    "规则 %s 处理名称 '%s' 时出错，已跳过", type(rule).__name__, safe_name
                )
                continue
            if result is not None:
                return {
                    "category": result.category,
                    "confidence": result.confidence,
                    "reason": result.reason,
                    "save_path": result.save_path,
                }
        return {
            "category": "其他",
            "confidence": "low",
            "reason": "no_match",
            "save_path": "其他",
        }

    def get_cache_stats(self) -> dict:
        """返回缓存统计：size / hits / misses / hit_rate_percent。"""
        with self._cache_lock:
            size = len(self._cache)
            hits = self._cache_hits
            misses = self._cache_misses
        total = hits + misses
        hit_rate = round(100.0 * hits / total, 1) if total else 0.0
        return {
            "cache": {
                "size": size,
                "hits": hits,
                "misses": misses,
                "hit_rate_percent": hit_rate,
            }
        }

    def clear_cache(self) -> None:
        """清空缓存、递增代际号并重置统计计数。"""
        with self._cache_lock:
            self._generation += 1
            self._cache.clear()
            self._cache_hits = 0
            self._cache_misses = 0

    def reload_rules(self) -> dict:
        """Reload file-backed rules in the chain.

        只要任意一条规则实际重载成功即递增代际号并清缓存（即使另一条规则失败，
        已成功重载的规则变更绝不能被陈旧缓存遮蔽）。
        """
        reloaded = 0
        failed: List[str] = []
        for rule in self._rule_chain:
            if not getattr(rule, "reloadable", True):
                continue
            reload_rule = getattr(rule, "reload", None)
            if reload_rule is None:
                continue
            if reload_rule():
                reloaded += 1
            else:
                failed.append(type(rule).__name__)
        if reloaded:
            self.clear_cache()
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
        out: list[tuple[int, dict]] = []
        for item in items:
            idx = item.get("index", -1)
            result = self._engine.classify_name(item.get("name", ""))
            out.append((idx, result))
        return out

    async def classify_stream_batch(
        self,
        items: list[dict],
        on_result: Callable[[int, dict], None] | None = None,
    ) -> list[dict]:
        """流式批量分类 — CPU 密集正则匹配下沉工作线程，避免大批量阻塞事件循环。"""
        if not items:
            return []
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
    """占位 UsageStats — 保持分类器协议兼容"""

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
