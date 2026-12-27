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
        followable = root.ok and self._max_links > 0 and not is_detail_url(self.root_url)
        level_urls = (
            await _extract_links_async(root.html, root.url, limit=self._max_links)
            if followable
            else []
        )
        if (
            followable
            and not level_urls
            and self._config.browser_fallback
            and bool(_SCRIPT_TAG_RE.search(root.html or ""))
        ):
            log.info("根页只有脚本没有详情链接，改用浏览器重取一次: %s", root.url)
            retried = await self._fetch_root(force_browser=True)
            if retried.ok:
                root = retried
                level_urls = await _extract_links_async(root.html, root.url, limit=self._max_links)
        root.is_root = True
        root.detail_links = len(level_urls)
        yield root.as_event()
        if not root.ok or not level_urls:
            return

        self._seen.update(level_urls)
        level = 1
        while level_urls and level <= self.depth:
            next_level: list[str] = []
            failed: list[str] = []
            async for page in self._fetch_many(level_urls):
                yield page.as_event()
                if not page.ok:
                    failed.append(page.url)
                    continue
                if level >= self.depth:
                    continue
                for link in await _extract_links_async(page.html, page.url):
                    if len(self._seen) > self._max_links:
                        break
                    if link not in self._seen:
                        self._seen.add(link)
                        next_level.append(link)
            if level == 1 and failed and not self._browser_all and self._detail_ok == 0:
                async for rescued in self._browser_rescue(failed):
                    yield rescued.as_event()
                    if level >= self.depth:
                        continue
                    for link in await _extract_links_async(rescued.html, rescued.url):
                        if len(self._seen) > self._max_links:
                            break
                        if link not in self._seen:
                            self._seen.add(link)
                            next_level.append(link)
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

    async def _browser_rescue(self, failed: list[str]) -> AsyncGenerator[PageFetch, None]:
        if not failed:
            return
        probe_url, rest = failed[0], failed[1:]
        probe = await self._fetch(probe_url, force_browser=True)
        if not probe.ok:
            return
        yield probe
        self._browser_all = True
        if not rest:
            return
        async for page in self._fetch_many(rest):
            if page.ok:
                yield page

    async def _fetch_one(self, url: str) -> PageFetch:
        try:
            admitted = await self._admit(url)
        except Exception as exc:
            return PageFetch(url=url, reason=FailureReason.UNSAFE_URL, message=str(exc)[:300])
        return await self._fetch(admitted)

    async def _fetch_many(self, urls: list[str]) -> AsyncGenerator[PageFetch, None]:
        """有界并发工作池 + 有界队列背压（maxsize=8），显式清理 worker 并转发异常避免队列死锁。"""
        if not urls:
            return
        results: asyncio.Queue[PageFetch | Exception] = asyncio.Queue(maxsize=8)
        url_iter = iter(urls)
        worker_count = min(max(1, int(self._config.per_host_concurrency)), len(urls))

        async def _worker() -> None:
            for target_url in url_iter:
                try:
                    page = await self._fetch_one(target_url)
                except Exception as exc:
                    await results.put(exc)
                    return
                await results.put(page)

        workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        try:
            for _ in range(len(urls)):
                item = await results.get()
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            for task in workers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
