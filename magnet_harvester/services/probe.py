"""带缓存、超时与代际号的下载中心健康探测（基于 cachetools.TTLCache）。

代际号（generation）用于彻底消除热替换并发撕裂：
旧探测协程在途期间若发生 invalidate()，旧探测返回后因代际号不匹配不会污染新缓存。
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable

from cachetools import TTLCache


class CachedProbe:
    """把一个「会慢、会失败」的探测包成带 TTL + 代际号的布尔缓存。"""

    def __init__(self, *, ttl: float = 10.0, timeout: float = 1.5):
        self._ttl = max(0.0, float(ttl))
        self._timeout = max(0.1, float(timeout))
        self._cache: TTLCache[str, bool] = TTLCache(
            maxsize=1, ttl=max(self._ttl, 1e-6), timer=time.monotonic
        )
        self._lock = asyncio.Lock()
        self._generation = 0
        self._reason: str | None = None

    def invalidate(self) -> None:
        """丢掉缓存值并递增代际号：底层客户端被热替换后，旧在途探测绝不回写中毒。"""
        self._generation += 1
        self._cache.clear()
        self._reason = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def last_reason(self) -> str | None:
        cached = self._cache.get("ok")
        return None if cached else self._reason

    async def read(self, probe: Callable[[], Awaitable[bool]]) -> bool:
        if self._ttl > 0 and "ok" in self._cache:
            return self._cache["ok"]
        async with self._lock:
            if self._ttl > 0 and "ok" in self._cache:
                return self._cache["ok"]
            observed_gen = self._generation
            try:
                value = await asyncio.wait_for(probe(), timeout=self._timeout)
            except asyncio.TimeoutError:
                value = False
                reason: str | None = (
                    f"探测在 {self._timeout:g} 秒内没拿到回答"
                    "（下载中心可能离线、桥接地址不通，或上一次探测还没返回）"
                )
            except Exception:
                value = False
                reason = "探测失败（原因见 NAS 日志）"
            else:
                reason = None

            result = bool(value)
            # 仅当代际号未变化（期间无 invalidate/热替换）时才写入缓存
            if self._generation == observed_gen:
                self._reason = reason
                if self._ttl > 0:
                    self._cache["ok"] = result
            return result
