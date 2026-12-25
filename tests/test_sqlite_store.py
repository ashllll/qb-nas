"""Tests for SQLiteItemStore — persistent ItemStore adapter."""

from __future__ import annotations

import os
import tempfile

import pytest

from magnet_harvester.store import SQLiteItemStore
from magnet_harvester.models import MagnetItem, TaskStatus


@pytest.fixture
def db_path():
    """Create a temporary database file path."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        path = f.name
    yield path
    # Cleanup: close any lingering connections
    try:
        os.unlink(path)
    except (PermissionError, FileNotFoundError):
        pass


@pytest.fixture
def store(db_path):
    """Create a SQLiteItemStore backed by a temporary database."""
    s = SQLiteItemStore(db_path)
    yield s
    # Final cleanup
    try:
        os.unlink(db_path)
    except (PermissionError, FileNotFoundError):
        pass


@pytest.fixture
def sample_item():
    return MagnetItem(
        hash="TESTHASH001",
        name="Test Movie 2024 2160p BluRay",
        magnet="magnet:?xt=urn:btih:TESTHASH001&dn=Test+Movie",
        size="15000000000",
        source_url="https://example.com/test",
        category="电影",
        save_path="电影",
        status=TaskStatus.pending,
        progress=0.0,
    )


class TestSQLiteItemStore:
    def test_add_and_get(self, store, sample_item):
        """Adding an item should make it retrievable by hash."""
        assert store.add(sample_item) is True
        retrieved = store.get("TESTHASH001")
        assert retrieved is not None
        assert retrieved.hash == "TESTHASH001"
        assert retrieved.name == "Test Movie 2024 2160p BluRay"
        assert retrieved.category == "电影"
        assert retrieved.status == TaskStatus.pending

    def test_add_duplicate_returns_false(self, store, sample_item):
        """Adding the same item twice should return False the second time."""
        assert store.add(sample_item) is True
        assert store.add(sample_item) is False

    def test_get_nonexistent_returns_none(self, store):
        """Getting a nonexistent hash should return None."""
        assert store.get("NONEXISTENT") is None

    def test_update(self, store, sample_item):
        """Updating fields should persist changes."""
        store.add(sample_item)
        result = store.update("TESTHASH001", category="电视剧", progress=0.5)
        assert result is not None and result.category == "电视剧"

        updated = store.get("TESTHASH001")
        assert updated is not None
        assert updated.category == "电视剧"
        assert updated.progress == 0.5

    def test_update_nonexistent_returns_none(self, store):
        """Updating a nonexistent item should return None."""
        assert store.update("NONEXISTENT", category="电影") is None

    def test_update_unknown_field_returns_none(self, store, sample_item):
        """Updating with an unknown field should return None."""
        store.add(sample_item)
        assert store.update("TESTHASH001", invalid_field="value") is None

    def test_remove(self, store, sample_item):
        """Removing an item should delete it from the database."""
        store.add(sample_item)
        assert store.remove("TESTHASH001") is True
        assert store.get("TESTHASH001") is None

    def test_remove_nonexistent_returns_false(self, store):
        """Removing a nonexistent item should return False."""
        assert store.remove("NONEXISTENT") is False

    def test_list_all(self, store):
        """Listing without filters should return all items."""
        items = [
            MagnetItem(
                hash=f"HASH{i:03d}", name=f"Item {i}", magnet=f"magnet:?xt=urn:btih:HASH{i:03d}"
            )
            for i in range(5)
        ]
        for item in items:
            store.add(item)

        listed = store.list(limit=100)
        assert len(listed) == 5

    def test_list_with_category_filter(self, store):
        """Listing with category filter should return only matching items."""
        store.add(
            MagnetItem(
                hash="A001", name="Movie A", magnet="magnet:?xt=urn:btih:A001", category="电影"
            )
        )
        store.add(
            MagnetItem(
                hash="B001", name="Show B", magnet="magnet:?xt=urn:btih:B001", category="电视剧"
            )
        )
        store.add(
            MagnetItem(
                hash="C001", name="Anime C", magnet="magnet:?xt=urn:btih:C001", category="动漫"
            )
        )

        movies = store.list(category="电影", limit=100)
        assert len(movies) == 1
        assert movies[0].hash == "A001"

        tv = store.list(category="电视剧", limit=100)
        assert len(tv) == 1
        assert tv[0].hash == "B001"

    def test_list_limit(self, store):
        """List should respect the limit parameter."""
        for i in range(10):
            store.add(
                MagnetItem(
                    hash=f"HASH{i:03d}", name=f"Item {i}", magnet=f"magnet:?xt=urn:btih:HASH{i:03d}"
                )
            )
        assert len(store.list(limit=3)) == 3

    def test_list_zero_limit(self, store):
        """List with limit <= 0 should return empty."""
        assert store.list(limit=0) == []

    def test_search(self, store):
        """Search should find items by name substring."""
        store.add(
            MagnetItem(hash="S001", name="The Matrix 1999", magnet="magnet:?xt=urn:btih:S001")
        )
        store.add(
            MagnetItem(hash="S002", name="Matrix Reloaded", magnet="magnet:?xt=urn:btih:S002")
        )
        store.add(MagnetItem(hash="S003", name="Inception", magnet="magnet:?xt=urn:btih:S003"))

        results = store.search("matrix")
        assert len(results) == 2
        assert all("matrix" in r.name.lower() for r in results)

    def test_search_no_match(self, store):
        """Search with no match should return empty list."""
        results = store.search("nonexistent")
        assert results == []

    def test_count(self, store):
        """Count should reflect the number of stored items."""
        assert store.count == 0
        store.add(MagnetItem(hash="C001", name="Count Me", magnet="magnet:?xt=urn:btih:C001"))
        assert store.count == 1
        store.add(MagnetItem(hash="C002", name="Count Me Too", magnet="magnet:?xt=urn:btih:C002"))
        assert store.count == 2

    def test_stats(self, store):
        """Stats should correctly aggregate by category and status."""
        store.add(
            MagnetItem(
                hash="ST1",
                name="Stat 1",
                magnet="magnet:?xt=urn:btih:ST1",
                category="电影",
                status=TaskStatus.pending,
            )
        )
        store.add(
            MagnetItem(
                hash="ST2",
                name="Stat 2",
                magnet="magnet:?xt=urn:btih:ST2",
                category="电影",
                status=TaskStatus.downloading,
            )
        )
        store.add(
            MagnetItem(
                hash="ST3",
                name="Stat 3",
                magnet="magnet:?xt=urn:btih:ST3",
                category="电视剧",
                status=TaskStatus.success,
            )
        )
        store.add(
            MagnetItem(
                hash="ST4",
                name="Stat 4",
                magnet="magnet:?xt=urn:btih:ST4",
                category=None,
                status=TaskStatus.pending,
            )
        )

        s = store.stats()
        assert s.total == 4
        assert s.by_category.get("电影", 0) == 2
        assert s.by_category.get("电视剧", 0) == 1
        assert s.pending_count == 2  # ST1 + ST4 (uncategorized)

    def test_get_pending(self, store):
        """get_pending should return items with pending status and a category."""
        store.add(
            MagnetItem(
                hash="P001",
                name="Pending 1",
                magnet="magnet:?xt=urn:btih:P001",
                category="电影",
                status=TaskStatus.pending,
            )
        )
        store.add(
            MagnetItem(
                hash="P002",
                name="Pending 2",
                magnet="magnet:?xt=urn:btih:P002",
                category="电视剧",
                status=TaskStatus.pending,
            )
        )
        store.add(
            MagnetItem(
                hash="P003",
                name="Success 1",
                magnet="magnet:?xt=urn:btih:P003",
                category="电影",
                status=TaskStatus.success,
            )
        )
        store.add(
            MagnetItem(
                hash="P004",
                name="No Cat",
                magnet="magnet:?xt=urn:btih:P004",
                status=TaskStatus.pending,
            )
        )

        pending = store.get_pending()
        hashes = {p.hash for p in pending}
        assert "P001" in hashes
        assert "P002" in hashes
        assert "P003" not in hashes
        # P004 has no category — depends on SQL behavior; OK either way

    def test_get_hashes_by_prefix(self, store):
        """Hash prefix lookup should return matching full hashes."""
        store.add(
            MagnetItem(hash="ABCDEF123456", name="Alpha", magnet="magnet:?xt=urn:btih:ABCDEF123456")
        )
        store.add(
            MagnetItem(hash="ABCDEF789012", name="Beta", magnet="magnet:?xt=urn:btih:ABCDEF789012")
        )
        store.add(
            MagnetItem(hash="ZZZZZZZZZZZZ", name="Gamma", magnet="magnet:?xt=urn:btih:ZZZZZZZZZZZZ")
        )

        matches = store.get_hashes_by_prefix("ABCDEF")
        assert len(matches) == 2
        assert "ABCDEF123456" in matches
        assert "ABCDEF789012" in matches

    def test_clear(self, store):
        """Clear should remove all items from the database."""
        store.add(MagnetItem(hash="CLR001", name="Clear Me", magnet="magnet:?xt=urn:btih:CLR001"))
        store.add(
            MagnetItem(hash="CLR002", name="Clear Me Too", magnet="magnet:?xt=urn:btih:CLR002")
        )
        assert store.count == 2

        store.clear()
        assert store.count == 0
        assert store.list(limit=100) == []

    def test_persistence_across_instances(self, db_path):
        """Data written by one SQLiteItemStore instance should be readable by another."""
        store1 = SQLiteItemStore(db_path)
        store1.add(
            MagnetItem(
                hash="PERSIST001",
                name="Persistent Item",
                magnet="magnet:?xt=urn:btih:PERSIST001",
                category="电影",
            )
        )
        assert store1.count == 1
        del store1

        store2 = SQLiteItemStore(db_path)
        assert store2.count == 1
        retrieved = store2.get("PERSIST001")
        assert retrieved is not None
        assert retrieved.name == "Persistent Item"
        assert retrieved.category == "电影"

    def test_large_name_handling(self, store):
        """Handles long magnet names with special characters."""
        long_name = "Test.Movie.2024.2160p.BluRay.x264-GROUP " + "x" * 200
        item = MagnetItem(
            hash="LONGNAME01",
            name=long_name,
            magnet="magnet:?xt=urn:btih:LONGNAME01&dn=" + long_name[:100],
        )
        assert store.add(item) is True
        retrieved = store.get("LONGNAME01")
        assert retrieved is not None
        assert retrieved.name == long_name

    def test_update_preserves_unchanged_fields(self, store, sample_item):
        """Updating one field should not reset other fields."""
        sample_item = sample_item.model_copy(
            update={"category": "电影", "save_path": "电影", "progress": 0.75}
        )
        store.add(sample_item)

        store.update("TESTHASH001", progress=0.9)

        updated = store.get("TESTHASH001")
        assert updated is not None
        assert updated.progress == 0.9
        assert updated.category == "电影"  # Should be preserved
        assert updated.save_path == "电影"  # Should be preserved

    def test_stats_category_none_mapped_to_uncategorized(self, store):
        """category=None 的条目应统计到 '未分类' 键下，不应出现空字符串键。"""
        store.add(
            MagnetItem(
                hash="NOCAT001",
                name="No Category Item",
                magnet="magnet:?xt=urn:btih:NOCAT001",
                category=None,
            )
        )
        store.add(
            MagnetItem(
                hash="WITHCAT001",
                name="With Category",
                magnet="magnet:?xt=urn:btih:WITHCAT001",
                category="电影",
            )
        )

        s = store.stats()
        assert s.total == 2
        assert "未分类" in s.by_category, "category=None 应归入 '未分类'"
        assert s.by_category["未分类"] == 1
        assert "" not in s.by_category, "不应出现空字符串键"
        assert s.by_category.get("电影", 0) == 1


def test_add_raises_instead_of_silently_dropping_on_write_failure(tmp_path):
    """写库失败（locked/IO）不能返回 False：上报入口会把它当成「库里已有」，
    用户收到「已入库」但条目消失。必须抛出去走失败路径，让重试补上。"""
    from contextlib import contextmanager
    import sqlite3

    from sqlalchemy.exc import OperationalError as SAOperationalError

    from magnet_harvester.models import MagnetItem
    from magnet_harvester.store import SQLiteItemStore

    store = SQLiteItemStore(tmp_path / "items.db")
    item = MagnetItem(hash="D" * 40, name="x", magnet=f"magnet:?xt=urn:btih:{'D' * 40}")

    class LockedConnection:
        """连接可用，但一执行就报 database is locked（真实竞争时的形态）。"""

        def execute(self, *args, **kwargs):
            raise SAOperationalError(
                "INSERT",
                {},
                sqlite3.OperationalError("database is locked"),
            )

    @contextmanager
    def locked_tx():
        yield LockedConnection()

    store._db.sync_write_tx = locked_tx

    with pytest.raises((sqlite3.OperationalError, SAOperationalError)):
        store.add(item)


async def test_in_memory_db_async_store_and_jobs_initialize_schema():
    """BE-2: SQLiteDatabase(':memory:') 同步初始化后，async 连接仍能自动建表不报 no such table。"""
    from magnet_harvester.db import SQLiteDatabase
    from magnet_harvester.jobs import AsyncJobStore, JobStore

    db = SQLiteDatabase(":memory:")
    store = SQLiteItemStore(":memory:", db=db)
    jobs = AsyncJobStore(JobStore(":memory:", db=db))

    assert await store.a_count() == 0
    item = MagnetItem(
        hash="E" * 40,
        name="InMemory Async Item",
        magnet=f"magnet:?xt=urn:btih:{'E' * 40}",
        category="电影",
    )
    assert await store.a_add(item) is True
    assert await store.a_count() == 1
    assert (await store.a_stats()).by_category["电影"] == 1
    assert await jobs.list() == []
    await db.dispose()


async def test_legacy_naive_timestamps_migrated_and_newest_pagination_terminates(tmp_path):
    """BE-4: 旧库 naive 时间戳迁移为 +00:00，order='newest' 游标分页不重复、不死循环。"""
    import sqlite3

    db_file = tmp_path / "legacy.db"
    # 先用 store 建表，再直接注入旧格式 naive 时间戳行
    store1 = SQLiteItemStore(db_file)
    await store1._db.dispose()

    con = sqlite3.connect(db_file)
    try:
        for idx, h in enumerate(("1" * 40, "2" * 40, "3" * 40)):
            con.execute(
                """
                INSERT INTO magnet_items
                    (hash, name, magnet, status, progress, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', 0.0, ?, ?)
                """,
                (
                    h,
                    f"Legacy {idx}",
                    f"magnet:?xt=urn:btih:{h}",
                    f"2026-11-01T08:13:3{idx}.123456",
                    f"2026-11-01T08:13:3{idx}.123456",
                ),
            )
        con.commit()
    finally:
        con.close()

    # 重新打开触发迁移，并验证异步游标分页严格推进且无重复
    store2 = SQLiteItemStore(db_file)
    seen: list[str] = []
    cursor = None
    for _ in range(10):
        _, page, next_cursor, _ = await store2.a_query_items_page(
            order="newest", limit=1, cursor=cursor
        )
        for item in page:
            assert item.updated_at.tzinfo is not None
            assert item.updated_at.isoformat().endswith("+00:00")
            assert item.hash not in seen
            seen.append(item.hash)
        if not next_cursor:
            break
        cursor = next_cursor
    assert len(seen) == 3
    assert set(seen) == {"1" * 40, "2" * 40, "3" * 40}
    await store2._db.dispose()


def test_prefix_range_clause_handles_max_unicode_codepoint():
    """BE-18: 最大 Unicode 码点前缀不会触发 chr(0x110000) ValueError。"""
    from magnet_harvester.store import _prefix_range_clause

    clause, params = _prefix_range_clause("\U0010ffff")
    assert "hash >= :lo_0" in clause
    assert "hi_0" not in params
    assert params["lo_0"] == "\U0010ffff"
