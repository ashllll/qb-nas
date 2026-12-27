(function exposeMagnetItemState(global) {
  /* 状态 → 界面分组。未知状态单独落在 unknown：界面按中性显示原值，
     绝不把它塞进「失败」桶里（约定第 3 条：未知不许冒充暂停，也不许一律当失败）。 */
  const STATUS_BUCKETS = {
    pending: "waiting",
    classifying: "waiting",
    adding: "active",
    queued: "active",
    downloading: "active",
    paused: "paused",
    success: "done",
    error: "failed",
    skipped: "skipped",
  };

  function bucketOf(status) {
    return STATUS_BUCKETS[status] || "unknown";
  }

  const MAX_TOMBSTONES = 1000;
  const TOMBSTONE_TTL_MS = 10 * 60 * 1000;
  const MAX_SEEN_AT = 5000;

  class MagnetItemState {
    constructor({ parseTime } = {}) {
      this.items = new Map();
      this.selected = new Set();
      this.category = "all";
      this.statusFilter = "all";
      this.query = "";
      this.seenAt = new Map();
      this.removedAt = new Map();
      // 预计算小写检索串与排序时间戳，避免每次 renderTable O(N log N) 重复解析与小写化
      this._searchText = new Map();
      this._sortTs = new Map();
      this.parseTime =
        parseTime ||
        ((value) =>
          global.MagnetTime
            ? global.MagnetTime.parse(value)
            : Date.parse(value));
    }

    _indexItem(item) {
      this._searchText.set(
        item.hash,
        `${item.name || ""} ${item.category || ""} ${item.source_url || ""}`.toLowerCase()
      );
      const stamp = item.created_at || item.updated_at;
      this._sortTs.set(item.hash, stamp ? this.parseTime(stamp) : NaN);
    }

    sortTimeOf(item) {
      if (!item || !item.hash) return NaN;
      if (this._sortTs.has(item.hash)) return this._sortTs.get(item.hash);
      const stamp = item.created_at || item.updated_at;
      return stamp ? this.parseTime(stamp) : NaN;
    }

    _pruneMaps(now = Date.now()) {
      if (this.removedAt.size > 0) {
        for (const [hash, ts] of this.removedAt) {
          if (now - ts > TOMBSTONE_TTL_MS) this.removedAt.delete(hash);
        }
        while (this.removedAt.size > MAX_TOMBSTONES) {
          const oldest = this.removedAt.keys().next().value;
          if (oldest === undefined) break;
          this.removedAt.delete(oldest);
        }
      }
      let skipped = 0;
      while (this.seenAt.size > MAX_SEEN_AT) {
        const oldest = this.seenAt.keys().next().value;
        if (oldest === undefined) break;
        if (this.items.has(oldest)) {
          // 保留当前可见页内的原始服务端版本时间戳，移至 Map 尾部继续淘汰不可见条目
          const prevTs = this.seenAt.get(oldest);
          this.seenAt.delete(oldest);
          this.seenAt.set(oldest, prevTs);
          skipped += 1;
          if (skipped > this.items.size) break;
          continue;
        }
        this.seenAt.delete(oldest);
      }
    }

    versionOf(item) {
      const stamp = item && item.updated_at;
      if (!stamp) return NaN;
      const time = this.parseTime(stamp);
      return Number.isFinite(time) ? time : NaN;
    }

    /* 全量快照。默认保留仍存在的勾选：重连/刷新不该悄悄清掉用户的选择。 */
    reset(items = [], { keepSelection = true } = {}) {
      const keep = keepSelection ? new Set(this.selected) : new Set();
      this.clear();
      this.upsertMany(items);
      keep.forEach((hash) => {
        if (this.items.has(hash)) this.selected.add(hash);
      });
    }

    /* 服务端分页视图更新：仅替换当前页可见数据，绝不清空跨页勾选集合与版本表；
       若在途 WS 已推送更新版本（seenAt 拒绝旧快照），保留内存中的较新条目不丢失。 */
    setPage(items = []) {
      const prevItems = new Map(this.items);
      this.items.clear();
      this._searchText.clear();
      this._sortTs.clear();
      for (const item of items || []) {
        if (!item || !item.hash) continue;
        if (!this.upsert(item)) {
          const prev = prevItems.get(item.hash);
          if (prev && !this.removedAt.has(item.hash)) {
            this.items.set(prev.hash, prev);
            this._indexItem(prev);
          }
        }
      }
      this._pruneMaps();
    }

    upsert(item) {
      if (!item || !item.hash) return false;
      const version = this.versionOf(item);
      const removed = this.removedAt.get(item.hash);
      if (Number.isFinite(removed)) {
        if (!Number.isFinite(version) || version <= removed) return false;
        this.removedAt.delete(item.hash);
      }
      if (Number.isFinite(version)) {
        const prev = this.seenAt.get(item.hash);
        if (Number.isFinite(prev) && version < prev) return false;
        this.seenAt.set(item.hash, version);
      }
      this.items.set(item.hash, item);
      this._indexItem(item);
      if (this.seenAt.size > MAX_SEEN_AT) this._pruneMaps();
      return true;
    }

    upsertMany(items) {
      if (!items || !items.length) return 0;
      let changed = 0;
      for (const item of items) {
        if (this.upsert(item)) changed += 1;
      }
      return changed;
    }

    reindex(item) {
      if (item && item.hash && this.items.has(item.hash)) {
        this._indexItem(item);
      }
    }

    clear() {
      this.items.clear();
      this.selected.clear();
      this.seenAt.clear();
      this.removedAt.clear();
      this._searchText.clear();
      this._sortTs.clear();
    }

    remove(hash, at = Date.now()) {
      if (!hash) return false;
      this.selected.delete(hash);
      this.seenAt.delete(hash);
      this._searchText.delete(hash);
      this._sortTs.delete(hash);
      this.removedAt.set(hash, at);
      this._pruneMaps(at);
      return this.items.delete(hash);
    }

    setFilter(category) {
      this.category = category;
    }

    setStatusFilter(bucket) {
      this.statusFilter = bucket || "all";
    }

    setQuery(query) {
      this.query = String(query || "").trim().toLowerCase();
    }

    matches(item) {
      if (this.category !== "all" && item.category !== this.category) {
        return false;
      }
      if (
        this.statusFilter !== "all" &&
        bucketOf(item.status) !== this.statusFilter
      ) {
        return false;
      }
      if (!this.query) return true;
      const hay =
        this._searchText.get(item.hash) ??
        `${item.name || ""} ${item.category || ""} ${item.source_url || ""}`.toLowerCase();
      return hay.includes(this.query);
    }

    visible() {
      const out = [];
      for (const item of this.items.values()) {
        if (this.matches(item)) out.push(item);
      }
      return out;
    }

    counts() {
      const result = {
        all: 0,
        waiting: 0,
        active: 0,
        paused: 0,
        done: 0,
        failed: 0,
        skipped: 0,
        unknown: 0,
      };
      for (const item of this.items.values()) {
        result.all += 1;
        result[bucketOf(item.status)] += 1;
      }
      return result;
    }

    select(hash, checked) {
      if (checked) this.selected.add(hash);
      else this.selected.delete(hash);
    }

    selectVisible(checked = true) {
      for (const item of this.visible()) this.select(item.hash, checked);
    }

    clearSelection() {
      this.selected.clear();
    }
  }

  MagnetItemState.bucketOf = bucketOf;
  MagnetItemState.STATUS_BUCKETS = STATUS_BUCKETS;
  global.MagnetItemState = MagnetItemState;
})(window);
