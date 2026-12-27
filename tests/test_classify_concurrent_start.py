"""
P1-6: 同步循环优化测试

缺陷: _stream_classify 中 classification_started 是顺序 await，items 多时慢
修复: 使用 asyncio.gather 并发执行 classification_started
"""

import pytest
from magnet_harvester.pipeline import HarvestPipeline
from magnet_harvester.store import InMemoryItemStore
from magnet_harvester.bus import MessageBus
from magnet_harvester.models import MagnetItem, TaskStatus


class FakeQBit:
    async def add_magnet(self, magnet: str, category: str, save_path: str) -> bool:
        return True

    async def ping(self) -> bool:
        return True

    def close(self):
        pass

    def is_healthy(self) -> bool:
        return True


class FakeClassifier:
    async def classify_stream_batch(self, items, on_result=None):
        for item in items:
            if on_result:
                on_result(
                    item["index"],
                    {"category": "电影", "save_path": "/movies", "confidence": "high"},
                )

    @property
    def usage(self):
        return self

    def as_dict(self):
        return {}

    def get_cache_stats(self):
        return {}


class FakeCrawler:
    max_depth = 3

    async def crawl(self, url, depth=1):
        yield {"type": "done", "total": 0, "url": url}


def make_item(hash_val: str) -> MagnetItem:
    return MagnetItem(
        hash=hash_val,
        name=f"Test {hash_val}",
        magnet=f"magnet:?xt=urn:btih:{hash_val}",
        status=TaskStatus.pending,
    )


@pytest.mark.asyncio
async def test_classify_start_is_batched():
    """验证 5 个 item 通过单次 started_many / classified_many 批量提交，无逐条串行开销。"""
    store = InMemoryItemStore()
    bus = MessageBus()

    class TrackedTransitions:
        def __init__(self):
            self.started_batches: list[list[str]] = []
            self.classified_batches: list[list[str]] = []
            self.failed_batches: list[list[str]] = []

        async def started_many(self, hashes):
            self.started_batches.append(list(hashes))
            return [make_item(h) for h in hashes]

        async def classified_many(self, pairs):
            self.classified_batches.append([h for h, _ in pairs])
            return [make_item(h) for h, _ in pairs]

        async def failed_many(self, hashes, error_msg: str):
            self.failed_batches.append(list(hashes))
            return []

    pipeline = HarvestPipeline(
        crawler=FakeCrawler(),
        classifier=FakeClassifier(),
        qbit=FakeQBit(),
        store=store,
        bus=bus,
    )
    tracked = TrackedTransitions()
    pipeline._classification = tracked

    items = [make_item(f"hash{i}") for i in range(5)]
    await pipeline._stream_classify(items)

    assert tracked.started_batches == [[f"hash{i}" for i in range(5)]]
    assert tracked.classified_batches == [[f"hash{i}" for i in range(5)]]
    assert tracked.failed_batches == []
