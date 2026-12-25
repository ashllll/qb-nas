"""Read-only Magnet item query helpers."""

from __future__ import annotations

from magnet_harvester.models import bucket_counts_from_by_status
from magnet_harvester.store import ItemStore
from magnet_harvester.utils.serializers import item_payload, item_summary


class ItemQueryExecutor:
    """Formats read-only Magnet item queries behind a small interface."""

    def __init__(self, store: ItemStore):
        self._store = store

    async def page_items(
        self,
        *,
        category: str | None = None,
        status: str = "all",
        status_bucket: str | None = None,
        q: str | None = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "name",
        cursor: str | None = None,
    ) -> dict:
        limit = max(0, min(limit, 500))
        offset = max(0, min(offset, 10000))  # 硬上限，防止大 offset 导致内存 DoS
        query_page = getattr(self._store, "query_items_page", None)
        if callable(query_page):
            total, items, next_cursor, counts = await query_page(
                category=category,
                status=status,
                status_bucket=status_bucket,
                q=q,
                limit=limit,
                offset=offset,
                order=order,
                cursor=cursor,
            )
            return {
                "total": total,
                "limit": limit,
                "offset": 0 if cursor is not None else offset,
                "order": order,
                "next_cursor": next_cursor,
                "counts": counts,
                "items": [item_payload(item) for item in items],
            }

        total, items = await self._store.count_and_page(
            category=category,
            status=status,
            limit=limit,
            offset=offset,
            order=order,
        )
        stats = await self._store.stats()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "order": order,
            "next_cursor": None,
            "counts": bucket_counts_from_by_status(stats.by_status),
            "items": [item_payload(item) for item in items],
        }

    async def search_items(self, *, query: str, limit: int = 20) -> dict:
        limit = max(1, min(int(limit), 200))
        hits = await self._store.search(query, limit=limit)
        return {"count": len(hits), "results": [item_summary(item) for item in hits]}
