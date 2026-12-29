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

  function parseVersion(value) {
    if (typeof value === "number") {
      return Number.isInteger(value) && value >= 0 ? value : -1;
    }
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (!trimmed) return -1;
      const num = Number(trimmed);
      return Number.isInteger(num) && num >= 0 ? num : -1;
    }
    return -1;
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
      this.seenVersion = new Map();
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
        this.seenVersion.delete(oldest);
      }
      let verSkipped = 0;
      while (this.seenVersion.size > MAX_SEEN_AT) {
        const oldest = this.seenVersion.keys().next().value;
        if (oldest === undefined) break;
        if (this.items.has(oldest)) {
          const prevVer = this.seenVersion.get(oldest);
          this.seenVersion.delete(oldest);
          this.seenVersion.set(oldest, prevVer);
          verSkipped += 1;
          if (verSkipped > this.items.size) break;
          continue;
        }
        this.seenVersion.delete(oldest);
      }
    }

    parseVersion(value) {
      return parseVersion(value);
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
       若在途 WS 已推送更新版本（seenAt/seenVersion 拒绝旧快照），保留内存中的较新条目不丢失；
       可选 preserveHashes 用于全量视图下保留在途期间 WS 新到达且尚未进入旧快照的条目。 */
    setPage(items = [], { preserveHashes = null } = {}) {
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
      if (preserveHashes) {
        for (const hash of preserveHashes) {
          if (!hash || this.items.has(hash) || this.removedAt.has(hash)) {
            continue;
          }
          const prev = prevItems.get(hash);
          if (prev) {
            this.items.set(prev.hash, prev);
            this._indexItem(prev);
          }
        }
      }
      this._pruneMaps();
    }

    upsert(item) {
      if (!item || !item.hash) return false;
      const key = item.hash;
      const incomingTs = this.versionOf(item);
      const removed = this.removedAt.get(key);
      if (Number.isFinite(removed)) {
        if (!Number.isFinite(incomingTs) || incomingTs <= removed) return false;
        this.removedAt.delete(key);
      }
      const incomingVer = parseVersion(item.version);
      const prevVer = this.seenVersion.get(key) ?? -1;
      const prevTs = this.seenAt.get(key);

      if (prevVer >= 0 && incomingVer >= 0) {
        if (incomingVer < prevVer) return false;
        if (
          incomingVer === prevVer &&
          Number.isFinite(incomingTs) &&
          Number.isFinite(prevTs) &&
          incomingTs < prevTs
        ) {
          return false;
        }
      } else if (Number.isFinite(incomingTs)) {
        if (Number.isFinite(prevTs) && incomingTs < prevTs) return false;
      }

      const prevItem = this.items.get(key);
      if (prevItem && prevItem !== item) {
        for (const [field, val] of Object.entries(prevItem)) {
          if (item[field] === undefined) item[field] = val;
        }
      }

      if (Number.isFinite(incomingTs)) {
        const versionAdvanced =
          incomingVer >= 0 && prevVer >= 0 && incomingVer > prevVer;
        const nextTs =
          versionAdvanced || !Number.isFinite(prevTs)
            ? incomingTs
            : Math.max(prevTs, incomingTs);
        this.seenAt.set(key, nextTs);
      }
      if (incomingVer >= 0) {
        this.seenVersion.set(
          key,
          prevVer >= 0 ? Math.max(prevVer, incomingVer) : incomingVer
        );
      }
      this.items.set(key, item);
      this._indexItem(item);
      if (
        this.seenAt.size > MAX_SEEN_AT ||
        this.seenVersion.size > MAX_SEEN_AT
      ) {
        this._pruneMaps();
      }
      return true;
    }

    recordEventVersion(msgOrHash, maybeMsg) {
      const msg =
        typeof msgOrHash === "string"
          ? { ...(maybeMsg || {}), hash: msgOrHash }
          : msgOrHash;
      if (!msg || !msg.hash) return;
      const key = msg.hash;
      const incomingVer = parseVersion(msg.version);
      const prevVer = this.seenVersion.get(key) ?? -1;
      const incomingTs = this.versionOf(msg);
      const prevTs = this.seenAt.get(key);
      if (Number.isFinite(incomingTs)) {
        const versionAdvanced =
          incomingVer >= 0 && prevVer >= 0 && incomingVer > prevVer;
        const nextTs =
          versionAdvanced || !Number.isFinite(prevTs)
            ? incomingTs
            : Math.max(prevTs, incomingTs);
        this.seenAt.set(key, nextTs);
      }
      if (incomingVer >= 0) {
        this.seenVersion.set(
          key,
          prevVer >= 0 ? Math.max(prevVer, incomingVer) : incomingVer
        );
      }
      if (
        this.seenAt.size > MAX_SEEN_AT ||
        this.seenVersion.size > MAX_SEEN_AT
      ) {
        this._pruneMaps();
      }
    }

    isStaleEvent(msg) {
      if (!msg || !msg.hash) return false;
      const key = msg.hash;
      const incomingTs = this.versionOf(msg);
      const removed = this.removedAt.get(key);
      if (Number.isFinite(removed)) {
        if (!Number.isFinite(incomingTs) || incomingTs <= removed) return true;
      }
      const incomingVer = parseVersion(msg.version);
      const prevVer = this.seenVersion.get(key) ?? -1;
      const prevTs = this.seenAt.get(key);
      if (incomingVer >= 0 && prevVer >= 0) {
        if (incomingVer < prevVer) return true;
        if (incomingVer > prevVer) return false;
      }
      return (
        Number.isFinite(prevTs) &&
        Number.isFinite(incomingTs) &&
        incomingTs < prevTs
      );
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
      this.seenVersion.clear();
      this.removedAt.clear();
      this._searchText.clear();
      this._sortTs.clear();
    }

    remove(hash, at = Date.now()) {
      if (!hash) return false;
      const parsedAt =
        typeof at === "string"
          ? this.parseTime(at)
          : typeof at === "number"
            ? at
            : NaN;
      const effectiveAt = Number.isFinite(parsedAt) ? parsedAt : Date.now();
      this.selected.delete(hash);
      this.seenAt.delete(hash);
      this.seenVersion.delete(hash);
      this._searchText.delete(hash);
      this._sortTs.delete(hash);
      this.removedAt.set(hash, effectiveAt);
      this._pruneMaps(effectiveAt);
      return this.items.delete(hash);
    }

    setFilter(category) {
      this.category = category;
    }

    setStatusFilter(bucket) {
      this.statusFilter = bucket || "all";
    }

    setQuery(query) {
      this.query = String(query || "")
        .trim()
        .toLowerCase();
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
  MagnetItemState.parseVersion = parseVersion;
  MagnetItemState.STATUS_BUCKETS = STATUS_BUCKETS;
  global.MagnetItemState = MagnetItemState;
})(window);
