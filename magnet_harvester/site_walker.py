"""站点走查：从一个根 URL 走到磁力所在的页面，边走边交结果。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import urldefrag, urljoin, urlparse

from scrapling import Selector

from magnet_harvester.config import CrawlerConfig
from magnet_harvester.page_fetch import FailureReason, PageFetch, PageFetcher
from magnet_harvester.utils.url_validator import validate_crawl_url

log = logging.getLogger(__name__)

DETAIL_PATH_RE = re.compile(
    r"/(?:details?|torrent|view|resource|movie|subject|release|thread|topic)/[^/?#]+",
    re.IGNORECASE,
)
DETAIL_QUERY_RE = re.compile(r"[?&](?:id|tid|movie_id|detail|aid)=\d+", re.IGNORECASE)
LISTING_PATH_RE = re.compile(
    r"/(?:browse|search|category|categories|tag|tags|page|user|users|login|register)/",
    re.IGNORECASE,
)
HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_SCRIPT_TAG_RE = re.compile(r"<script\b", re.IGNORECASE)
_OFFLOAD_HTML_BYTES = 65536
_WORKER_DONE = object()


def is_detail_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path or "/"
    if LISTING_PATH_RE.search(path):
        return False
    if DETAIL_PATH_RE.search(path):
        return True
    return bool(DETAIL_QUERY_RE.search("?" + (parsed.query or "")))


def extract_detail_links(html: str, base_url: str, *, limit: int | None = None) -> list[str]:
    """基于 scrapling.Selector 按文档顺序抽出去重后的详情页链接（自动处理 <base href>、&amp; 与注释隔离）。"""
    if not html:
        return []
    base_host = (urlparse(base_url).hostname or "").lower()
    effective_base = base_url
    try:
        selector = Selector(html)
        base_href = selector.css("base::attr(href)").get()
        if base_href:
            resolved_base = urljoin(base_url, str(base_href).strip())
            if (urlparse(resolved_base).hostname or "").lower() == base_host:
                effective_base = resolved_base
        raw_hrefs = [str(h) for h in selector.css("a::attr(href)").getall() if h]
    except Exception:
        raw_hrefs = HREF_RE.findall(html)

    seen: set[str] = set()
    links: list[str] = []
    for raw in raw_hrefs:
        href = raw.strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "data:")):
            continue
        candidate = urldefrag(urljoin(effective_base, href))[0]
        parsed = urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() != base_host:
            continue
        if candidate == base_url or candidate in seen or not is_detail_url(candidate):
            continue
        seen.add(candidate)
        links.append(candidate)
        if limit is not None and len(links) >= limit:
            break
    return links


async def _extract_links_async(html: str, base_url: str, *, limit: int | None = None) -> list[str]:
    if len(html) >= _OFFLOAD_HTML_BYTES:
        return await asyncio.to_thread(extract_detail_links, html, base_url, limit=limit)
    return extract_detail_links(html, base_url, limit=limit)


class MagnetPageWalker:
    """根页 → 详情页的事件流（有界工作池 + 有界队列背压，直接复用 PageFetch）。"""

    def __init__(
        self,
        *,
        root_url: str,
        depth: int,
        config: CrawlerConfig,
        fetcher: PageFetcher,
        admission: Any,
        max_pages: int | None = None,
    ) -> None:
        self.root_url = root_url
        self.depth = max(1, int(depth))
        self._config = config
        self._fetcher = fetcher
        self._admission = admission
        self._max_links = config.max_detail_links if max_pages is None else max(0, int(max_pages))
        self._browser_all = False
        self._detail_ok = 0
        self._seen: set[str] = {root_url}
        self.errors: list[dict[str, str]] = []
        self._admitted_hosts: set[str] = set()
        self._admit_locks: dict[str, asyncio.Lock] = {}

    async def stream(self) -> AsyncGenerator[dict[str, Any], None]:
        root = await self._fetch_root()
        followable = (
            root.ok
            and self._max_links > 0
            and not is_detail_url(self.root_url)
            and not is_detail_url(root.url)
        )
        level_urls = (
            await _extract_links_async(root.html, root.url, limit=self._max_links)
            if followable
            else []
        )
        if (
            followable
            and not level_urls
            and root.via != "browser"
            and self._config.browser_fallback
            and bool(_SCRIPT_TAG_RE.search(root.html or ""))
        ):
            log.info("根页只有脚本没有详情链接，改用浏览器重取一次: %s", root.url)
            retried = await self._fetch_root(force_browser=True)
            if retried.ok:
                root = retried
                if not is_detail_url(root.url):
                    level_urls = await _extract_links_async(
                        root.html, root.url, limit=self._max_links
                    )
        root.is_root = True
        root.detail_links = len(level_urls)
        yield root.as_event()
        if not root.ok or not level_urls:
            return

        self._seen.update(level_urls)
        level = 1
        while level_urls and level <= self.depth:
            next_level: list[str] = []
            can_rescue = (
                level == 1 and not self._browser_all and bool(self._config.browser_fallback)
            )
            failed_pages: list[tuple[str, PageFetch]] = []
            async for target_url, page in self._fetch_many_pairs(level_urls):
                if not page.ok:
                    if can_rescue:
                        failed_pages.append((target_url, page))
                    else:
                        yield page.as_event()
                    continue
                yield page.as_event()
                if level >= self.depth:
                    continue
                for link in await _extract_links_async(page.html, page.url):
                    if len(self._seen) > self._max_links:
                        break
                    if link not in self._seen:
                        self._seen.add(link)
                        next_level.append(link)
            if can_rescue and failed_pages:
                if not self._browser_all and self._detail_ok == 0:
                    rescued_urls: set[str] = set()
                    rescuable = [
                        (target_url, p)
                        for target_url, p in failed_pages
                        if p.reason is not FailureReason.UNSAFE_URL and p.status != 410
                    ]
                    # 优先将非 404（如 BLOCKED/403/429/503/TIMEOUT）排在前面作为首条探针，
                    # 避免单页 404 误杀后续反爬/Challenge 页，且统一使用原始 target_url。
                    rescuable.sort(key=lambda pair: 1 if pair[1].status == 404 else 0)
                    failed_urls = list(dict.fromkeys(target_url for target_url, _ in rescuable))
                    async for rescued_target, rescued in self._browser_rescue_pairs(failed_urls):
                        rescued_urls.add(rescued_target)
                        rescued_urls.add(rescued.url)
                        yield rescued.as_event()
                        if level >= self.depth:
                            continue
                        for link in await _extract_links_async(rescued.html, rescued.url):
                            if len(self._seen) > self._max_links:
                                break
                            if link not in self._seen:
                                self._seen.add(link)
                                next_level.append(link)
                    for target_url, failed_page in failed_pages:
                        if target_url not in rescued_urls and failed_page.url not in rescued_urls:
                            yield failed_page.as_event()
                else:
                    for _, failed_page in failed_pages:
                        yield failed_page.as_event()
            level_urls = next_level
            level += 1

    async def _admit(self, url: str) -> str:
        candidate = url.strip()
        validate_crawl_url(candidate, allow_fake_ip=self._config.allow_fake_ip)
        host = (urlparse(candidate).hostname or "").lower()
        if host in self._admitted_hosts:
            return candidate
        lock = self._admit_locks.setdefault(host, asyncio.Lock())
        async with lock:
            if host in self._admitted_hosts:
                return candidate
            admitted = await self._admission.admit(candidate)
            self._admitted_hosts.add(host)
            return admitted

    async def _fetch_root(self, *, force_browser: bool = False) -> PageFetch:
        try:
            admitted = await self._admit(self.root_url)
        except Exception as exc:
            return PageFetch(
                url=self.root_url,
                reason=FailureReason.UNSAFE_URL,
                message=str(exc)[:300],
            )
        return await self._fetch(admitted, is_root=True, force_browser=force_browser)

    def _allow_browser(self, *, is_root: bool = False) -> bool:
        return self._browser_all or is_root

    async def _fetch(
        self, url: str, *, is_root: bool = False, force_browser: bool = False
    ) -> PageFetch:
        allow = True if force_browser else self._allow_browser(is_root=is_root)
        browser_first = force_browser or (self._browser_all and not is_root)
        page = await self._fetcher.fetch(url, allow_browser=allow, browser_first=browser_first)
        if is_root and page.ok and page.via == "browser":
            self._browser_all = True
        if page.ok and not is_root:
            self._detail_ok += 1
        return page

    async def _browser_rescue_pairs(
        self, failed: list[str]
    ) -> AsyncGenerator[tuple[str, PageFetch], None]:
        if not failed:
            return
        probe_url: str | None = None
        admitted_probe: str | None = None
        rest_start = 0
        for idx, candidate in enumerate(failed):
            try:
                admitted_probe = await self._admit(candidate)
            except Exception as exc:
                log.warning("浏览器救回跳过不安全 URL %s: %s", candidate, exc)
                continue
            probe_url = candidate
            rest_start = idx + 1
            break
        if probe_url is None or admitted_probe is None:
            return
        probe = await self._fetch(admitted_probe, force_browser=True)
        if not probe.ok:
            return
        yield probe_url, probe
        self._browser_all = True
        rest = failed[rest_start:]
        if not rest:
            return
        async for target_url, page in self._fetch_many_pairs(rest):
            if page.ok:
                yield target_url, page

    async def _browser_rescue(self, failed: list[str]) -> AsyncGenerator[PageFetch, None]:
        async for _, page in self._browser_rescue_pairs(failed):
            yield page

    async def _fetch_one(self, url: str) -> PageFetch:
        try:
            admitted = await self._admit(url)
        except Exception as exc:
            return PageFetch(url=url, reason=FailureReason.UNSAFE_URL, message=str(exc)[:300])
        return await self._fetch(admitted)

    async def _fetch_many_pairs(
        self, urls: list[str]
    ) -> AsyncGenerator[tuple[str, PageFetch], None]:
        """有界并发工作池 + 有界队列背压（maxsize=8），每个 worker 在 finally 放入哨兵防死锁。"""
        if not urls:
            return
        results: asyncio.Queue[tuple[str, PageFetch] | BaseException | object] = asyncio.Queue(
            maxsize=8
        )
        url_iter = iter(urls)
        worker_count = min(max(1, int(self._config.per_host_concurrency)), len(urls))

        async def _worker() -> None:
            try:
                for target_url in url_iter:
                    try:
                        page = await self._fetch_one(target_url)
                    except asyncio.CancelledError:
                        raise
                    except BaseException as exc:
                        await results.put(exc)
                        return
                    await results.put((target_url, page))
            finally:
                while True:
                    try:
                        results.put_nowait(_WORKER_DONE)
                        break
                    except asyncio.QueueFull:
                        try:
                            await results.put(_WORKER_DONE)
                            break
                        except asyncio.CancelledError:
                            break

        workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        finished_workers = 0
        try:
            while finished_workers < worker_count:
                item = await results.get()
                if item is _WORKER_DONE:
                    finished_workers += 1
                    continue
                if isinstance(item, BaseException):
                    raise item
                yield item  # type: ignore[misc]
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _fetch_many(self, urls: list[str]) -> AsyncGenerator[PageFetch, None]:
        async for _, page in self._fetch_many_pairs(urls):
            yield page
