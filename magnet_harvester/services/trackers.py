"""固定公共源的 Tracker 缓存；只为新磁力提交追加参数。

特性：
- 网络拉取无锁执行 + Singleflight 合并并发刷新，PUT /api/trackers 毫秒级返回不阻塞
- 失败采用 tenacity 指数退避（5m → 15m → 1h → 6h，可被 _wake 立即中断）+ 单调时钟免疫 NTP 回拨
- 复用共享原子写工具，自动路径落盘前复查 enabled
- 严格校验 Tracker URL（阻断私网/环回/元数据 IP、port==0、UDP 缺端口、反斜杠与 Cc 控制字符）
- RFC 3986 单次 unquote 精确保留 `+` 与防 `%252B` 双重解码，单磁力上限 30 条 / 4096 字节
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, wait_exponential

from magnet_harvester.utils.atomic_io import atomic_write_text
from magnet_harvester.utils.bg_tasks import BGTaskManager
from magnet_harvester.utils.url_validator import URLValidationError, _validate_hostname

log = logging.getLogger(__name__)

SOURCE = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
SOURCES = (SOURCE, "https://cf.trackerslist.com/all.txt")
FETCH_TIMEOUT = 30.0
INTERVAL = timedelta(hours=24)
MAX_BYTES = 256 * 1024
MAX_CACHE_BYTES = 2 * 1024 * 1024
MAX_TRACKERS = 200
MAX_MAGNET_TRACKERS = 30
MAX_MAGNET_URI_BYTES = 4096
_FAILURE_RETRY_DELAYS = (300.0, 900.0, 3600.0, 21600.0)


class _TrackerRefreshFailed(Exception):
    """内部信号：触发 tenacity 失败退避重试。"""


def _has_control_chars(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def parse_trackers(text: str) -> list[str]:
    result: list[str] = []
    for line in text.splitlines():
        value = line.strip()
        if (
            not value
            or len(value) > 2048
            or "\\" in value
            or any(c.isspace() for c in value)
            or _has_control_chars(value)
        ):
            continue
        try:
            parsed = urlsplit(value)
            scheme = (parsed.scheme or "").lower()
            if (
                scheme not in {"udp", "http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                continue
            port = parsed.port
            if port is not None and port == 0:
                continue
            if scheme == "udp" and port is None:
                continue
            host = parsed.hostname
            _validate_hostname(host, allow_fake_ip=False)
            # 若是字面 IP，进一步确保全局公网地址（防御所有非公网网段）
            try:
                ip = ipaddress.ip_address(host.rstrip("."))
                if not ip.is_global:
                    continue
            except ValueError:
                pass
        except (ValueError, URLValidationError):
            continue
        if value not in result:
            result.append(value)
        if len(result) == MAX_TRACKERS:
            break
    return result


class TrackerService:
    def __init__(self, cache_path: Path | None, *, enabled: bool = True) -> None:
        self.cache_path = cache_path
        self.enabled = enabled
        self.trackers: list[str] = []
        self.last_success: datetime | None = None
        self.last_error: str | None = None
        self._due = datetime.now(timezone.utc)
        self._due_mono: float = time.monotonic()
        self._consecutive_failures = 0
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._task_manager: BGTaskManager | None = None
        self._inflight_refresh: asyncio.Task[tuple[list[str], str | None]] | None = None
        self._inflight_waiters = 0

    def _schedule_next(self, delta_seconds: float) -> None:
        delay = max(0.0, float(delta_seconds))
        self._due_mono = time.monotonic() + delay
        self._due = datetime.now(timezone.utc) + timedelta(seconds=delay)

    def _failure_backoff_seconds(self) -> float:
        idx = min(max(self._consecutive_failures - 1, 0), len(_FAILURE_RETRY_DELAYS) - 1)
        return _FAILURE_RETRY_DELAYS[idx]

    async def load(self) -> None:
        """只读本地缓存；网络由独立后台任务负责。坏缓存不影响下载。"""
        try:
            data = await asyncio.to_thread(self._read_cache)
            if data is None:
                return
            enabled = data["enabled"]
            if (
                not isinstance(enabled, bool)
                or not isinstance(data["trackers"], list)
                or not all(isinstance(x, str) for x in data["trackers"])
            ):
                raise ValueError("invalid cache")
            trackers = parse_trackers("\n".join(data["trackers"]))
            success = datetime.fromisoformat(data["last_success"]) if data["last_success"] else None
            if success is not None and success.tzinfo is None:
                raise ValueError("invalid timestamp")
            due = self._due
            now_utc = datetime.now(timezone.utc)
            if success:
                due = min(success + INTERVAL, now_utc + INTERVAL)
            self.enabled, self.trackers, self.last_success = enabled, trackers, success
            self._due = due
            self._due_mono = time.monotonic() + max(0.0, (due - now_utc).total_seconds())
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            self.last_error = "Tracker 缓存读取失败，将尝试重新刷新"

    def _read_cache(self) -> dict | None:
        if self.cache_path is None:
            return None
        try:
            with self.cache_path.open("r", encoding="utf-8") as file:
                text = file.read(MAX_CACHE_BYTES + 1)
            if len(text) > MAX_CACHE_BYTES:
                raise ValueError("cache too large")
            return json.loads(text)
        except FileNotFoundError:
            return None

    def _persist(self, enabled: bool, trackers: list[str], success: datetime | None) -> None:
        if self.cache_path is None:
            return
        payload = json.dumps(
            {
                "enabled": enabled,
                "trackers": trackers,
                "last_success": success.isoformat() if success else None,
            }
        )
        atomic_write_text(self.cache_path, payload, mode=0o600)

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
                self._consecutive_failures = 0
                self._schedule_next(INTERVAL.total_seconds())
            self._wake.set()

        # 原子写、内存提交及调度唤醒不可分割；重复取消也必须等提交结束才释放锁。
        task = BGTaskManager.spawn(
            commit(), task_manager=self._task_manager, name="tracker-cache-write"
        )
        cancelled = False
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.cancelled():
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
        trackers = parse_trackers(body.decode("utf-8", errors="ignore"))
        if not trackers:
            raise ValueError("Tracker 列表为空或格式无效")
        return trackers

    async def _fetch_sources(self) -> tuple[list[str], str | None]:
        async def fetch_one(source: str) -> tuple[list[str], str | None]:
            try:
                return await asyncio.wait_for(self._fetch(source), FETCH_TIMEOUT), None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return [], f"{source}（{type(exc).__name__}）"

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

    async def _fetch_sources_singleflight(self) -> tuple[list[str], str | None]:
        """无锁合并并发拉取；若全部等待方均取消则取消在途网络任务。"""
        task = self._inflight_refresh
        if task is None or task.done():
            task = asyncio.create_task(self._fetch_sources(), name="tracker-fetch-singleflight")
            self._inflight_refresh = task
        self._inflight_waiters += 1
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if self._inflight_waiters <= 1 and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            raise
        finally:
            self._inflight_waiters -= 1
            if self._inflight_refresh is task and (task.done() or self._inflight_waiters <= 0):
                self._inflight_refresh = None

    async def refresh(self, *, auto: bool = False) -> dict:
        """无锁网络拉取 + 临界区原子落盘：PUT /api/trackers 不再被 30s 网络拉取阻塞。"""
        trackers: list[str] = []
        error: str | None = None
        fetch_failed_exc: Exception | None = None
        try:
            trackers, error = await self._fetch_sources_singleflight()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            fetch_failed_exc = exc

        async with self._lock:
            if auto and not self.enabled:
                return self.status()
            if fetch_failed_exc is None and trackers:
                try:
                    await self._save(
                        self.enabled,
                        trackers,
                        datetime.now(timezone.utc),
                        refreshed=True,
                        error=error,
                    )
                    return self.status()
                except Exception as exc:
                    self.last_error = f"Tracker 刷新失败（{type(exc).__name__}），保留上次缓存"
            elif fetch_failed_exc is not None:
                self.last_error = (
                    f"Tracker 刷新失败（{type(fetch_failed_exc).__name__}），保留上次缓存"
                )
            else:
                self.last_error = error
            self._consecutive_failures += 1
            self._schedule_next(self._failure_backoff_seconds())
            self._wake.set()
            return self.status()

    def start(self, manager: BGTaskManager) -> None:
        self._task_manager = manager
        if self._task is None or self._task.done():
            self._task = manager.create(self._run(), name="tracker-refresh")

    async def _sleep_interruptible(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.0, delay))
        except asyncio.TimeoutError:
            return

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            if self.enabled:
                # 单调时钟计算剩余等待，彻底免疫 NTP 回拨
                delay = self._due_mono - time.monotonic()
                if delay <= 0:
                    retrying = AsyncRetrying(
                        wait=wait_exponential(multiplier=300, min=300, max=21600),
                        retry=retry_if_exception_type(_TrackerRefreshFailed),
                        sleep=self._sleep_interruptible,
                        reraise=False,
                    )
                    async for attempt in retrying:
                        with attempt:
                            if not self.enabled:
                                break
                            status = await self.refresh(auto=True)
                            if self._consecutive_failures > 0 and not status["count"]:
                                # 若由外部 _wake 唤醒，提前跳出退避重算
                                if self._wake.is_set():
                                    break
                                raise _TrackerRefreshFailed()
                            break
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
        # 按 RFC 3986 直接切分 query 并仅对 tr 做单次 unquote：
        # 绝不用 parse_qs/parse_qsl（其内部调用 unquote_plus 会破坏 `+`，且防 %252B 双重解码）。
        existing: set[str] = set()
        for part in parsed.query.split("&"):
            if not part:
                continue
            k, sep, v = part.partition("=")
            if sep and k == "tr":
                existing.add(unquote(v))

        base, separator, fragment = magnet.partition("#")
        current_bytes = len(magnet.encode("utf-8"))
        additions: list[str] = []
        total_trackers = len(existing)
        for tracker in self.trackers:
            if total_trackers >= MAX_MAGNET_TRACKERS:
                break
            if tracker in existing:
                continue
            encoded_param = "tr=" + quote(tracker, safe="")
            added_bytes = len(encoded_param.encode("utf-8")) + 1  # + '&'
            if current_bytes + added_bytes > MAX_MAGNET_URI_BYTES:
                break
            existing.add(tracker)
            additions.append(encoded_param)
            current_bytes += added_bytes
            total_trackers += 1

        if not additions:
            return magnet
        return (
            base
            + ("" if base.endswith(("?", "&")) else "&")
            + "&".join(additions)
            + (separator + fragment)
        )
