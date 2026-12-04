"""固定公共源的 Tracker 缓存；只为新磁力提交追加参数。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from magnet_harvester.utils.bg_tasks import BGTaskManager

SOURCE = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
SOURCES = (SOURCE, "https://cf.trackerslist.com/all.txt")
FETCH_TIMEOUT = 30.0
INTERVAL = timedelta(hours=24)
MAX_BYTES = 256 * 1024
MAX_CACHE_BYTES = 2 * 1024 * 1024
MAX_TRACKERS = 200


def parse_trackers(text: str) -> list[str]:
    result: list[str] = []
    for line in text.splitlines():
        value = line.strip()
        if not value or len(value) > 2048 or any(c.isspace() for c in value):
            continue
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme not in {"udp", "http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                continue
            _ = parsed.port
        except ValueError:
            continue
        if value not in result:
            result.append(value)
        if len(result) == MAX_TRACKERS:
            break
    return result


class TrackerService:
    def __init__(self, cache_path: Path, *, enabled: bool = True) -> None:
        self.cache_path = cache_path
        self.enabled = enabled
        self.trackers: list[str] = []
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self._due = datetime.now(timezone.utc)
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    async def load(self) -> None:
        """只读本地缓存；网络由独立后台任务负责。坏缓存不影响下载。"""
        try:
            data = await asyncio.to_thread(self._read_cache)
            if data is None:
                return
            enabled = data["enabled"]
            if not isinstance(enabled, bool) or not isinstance(data["trackers"], list):
                raise ValueError("invalid cache")
            trackers = parse_trackers("\n".join(data["trackers"]))
            success = datetime.fromisoformat(data["last_success"]) if data["last_success"] else None
            if success is not None and success.tzinfo is None:
                raise ValueError("invalid timestamp")
            due = self._due
            if success:
                due = min(success + INTERVAL, datetime.now(timezone.utc) + INTERVAL)
            # 完整校验（含时间运算）通过后才应用，坏缓存不能留下半更新状态。
            self.enabled, self.trackers, self.last_success = enabled, trackers, success
            self._due = due
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            self.last_error = "Tracker 缓存读取失败，将尝试重新刷新"

    def _read_cache(self) -> dict | None:
        try:
            with self.cache_path.open("r", encoding="utf-8") as file:
                text = file.read(MAX_CACHE_BYTES + 1)
            if len(text) > MAX_CACHE_BYTES:
                raise ValueError("cache too large")
            return json.loads(text)
        except FileNotFoundError:
            return None

    def _persist(self, enabled: bool, trackers: list[str], success: datetime | None) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".trackers-", dir=self.cache_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(
                    {
                        "enabled": enabled,
                        "trackers": trackers,
                        "last_success": success.isoformat() if success else None,
                    },
                    file,
                )
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.cache_path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    async def _save(
        self,
        enabled: bool,
        trackers: list[str],
        success: datetime | None,
        *,
        refreshed: bool = False,
        error: str | None = None,
    ) -> None:
        async def commit() -> None:
            await asyncio.to_thread(self._persist, enabled, trackers, success)
            self.enabled, self.trackers, self.last_success = enabled, trackers, success
            if refreshed:
                self.last_error = error
                self._due = datetime.now(timezone.utc) + INTERVAL
            self._wake.set()

        # 原子写、内存提交及调度唤醒不可分割；重复取消也必须等提交结束才释放锁。
        task = BGTaskManager.spawn(commit(), name="tracker-cache-write")
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
                    # 事件循环强制关闭时子任务本身也可能取消，不能对已取消任务忙循环。
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "count": len(self.trackers),
            "last_success": self.last_success.isoformat() if self.last_success else None,
            "last_error": self.last_error,
            "source": SOURCE,
            "sources": list(SOURCES),
            "next_refresh": self._due.isoformat() if self.enabled else None,
        }

    async def set_enabled(self, enabled: bool) -> dict:
        async with self._lock:
            await self._save(enabled, self.trackers, self.last_success)
            return self.status()

    async def _fetch(self, source: str = SOURCE) -> list[str]:
        # 不跟随重定向，不接受用户 URL；限制响应大小与请求时间。
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            async with client.stream("GET", source) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        raise ValueError("Tracker 列表过大")
        trackers = parse_trackers(body.decode("utf-8"))
        if not trackers:
            raise ValueError("Tracker 列表为空或格式无效")
        return trackers

    async def _fetch_sources(self) -> tuple[list[str], str | None]:
        async def fetch_one(source: str) -> tuple[list[str], str | None]:
            try:
                return await asyncio.wait_for(self._fetch(source), FETCH_TIMEOUT), None
            except Exception as exc:
                return [], f"{source}（{type(exc).__name__}）"

        # 每个源独立预算且并发：慢源超时不会取消或丢弃已成功的另一个源。
        results = await asyncio.gather(*(fetch_one(source) for source in SOURCES))
        trackers = list(dict.fromkeys(t for items, _ in results for t in items))[:MAX_TRACKERS]
        errors = [error for _, error in results if error]
        error = None
        if errors:
            prefix = "Tracker 部分源刷新失败：" if trackers else "Tracker 全部源刷新失败："
            error = prefix + "; ".join(errors)
            if not trackers:
                error += "，保留上次缓存"
        return trackers, error

    async def refresh(self) -> dict:
        async with self._lock:
            try:
                trackers, error = await self._fetch_sources()
                if trackers:
                    await self._save(
                        self.enabled,
                        trackers,
                        datetime.now(timezone.utc),
                        refreshed=True,
                        error=error,
                    )
                    return self.status()
                self.last_error = error
            except Exception as exc:
                self.last_error = f"Tracker 刷新失败（{type(exc).__name__}），保留上次缓存"
            self._due = datetime.now(timezone.utc) + INTERVAL
            self._wake.set()
            return self.status()

    def start(self, manager: BGTaskManager) -> None:
        if self._task is None or self._task.done():
            self._task = manager.create(self._run(), name="tracker-refresh")

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            if self.enabled:
                delay = (self._due - datetime.now(timezone.utc)).total_seconds()
                if delay <= 0:
                    await self.refresh()
                    continue
            else:
                delay = None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def augment(self, magnet: str) -> str:
        if not self.enabled or not magnet.lower().startswith("magnet:?"):
            return magnet
        parsed = urlsplit(magnet)
        existing = set(parse_qs(parsed.query).get("tr", []))
        additions = []
        for tracker in self.trackers:
            if tracker not in existing:
                existing.add(tracker)
                additions.append("tr=" + quote(tracker, safe=""))
        if not additions:
            return magnet
        # 原查询串逐字保留（包含已有 tr、名称及签名），只追加缺少的项。
        base, separator, fragment = magnet.partition("#")
        return (
            base
            + ("" if base.endswith(("?", "&")) else "&")
            + "&".join(additions)
            + (separator + fragment)
        )
