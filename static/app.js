const ICON_SYMBOLS = {
  play: "▶",
  "trash-2": "⌫",
  search: "⌕",
  "list-checks": "☑",
  square: "□",
  tags: "◇",
  download: "⇣",
  inbox: "▱",
  "settings-2": "⚙",
  "plug-zap": "↯",
  radar: "◎",
  library: "▥",
  "loader-circle": "◌",
  "circle-alert": "!",
  "circle-check": "✓",
  info: "i",
  "refresh-cw": "⟳",
};

const BUILTIN_CATEGORIES = new Set([
  "电影",
  "电视剧",
  "动漫",
  "音乐",
  "游戏",
  "软件",
  "综艺",
  "纪录片",
  "其他",
  "pending",
]);

const STATIC_FILTER_CATEGORIES = new Set([
  "all",
  "电影",
  "电视剧",
  "动漫",
  "音乐",
  "游戏",
  "软件",
  "综艺",
  "纪录片",
  "其他",
]);

const FIELD_LINES = [
  { y0: 12, cpY: 4, y1: 14 },
  { y0: 16, cpY: 2, y1: 16 },
  { y0: 20, cpY: 6, y1: 18 },
  { y0: 10, cpY: 14, y1: 12 },
  { y0: 22, cpY: 10, y1: 20 },
];

const $ = (id) => document.getElementById(id);

/* 零 XSS DOM 构造器：全程 createElement + textContent，绝不触碰 innerHTML。 */
function el(tag, props, ...children) {
  const node = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null) continue;
      if (k.startsWith("aria-")) {
        node.setAttribute(k, String(v));
        continue;
      }
      if (v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k === "dataset") Object.assign(node.dataset, v);
      else if (
        k === "checked" ||
        k === "disabled" ||
        k === "hidden" ||
        k === "value" ||
        k === "title" ||
        k === "id" ||
        k === "type" ||
        k === "href" ||
        k === "target" ||
        k === "rel"
      ) {
        node[k] = v;
      } else {
        node.setAttribute(k, String(v));
      }
    }
  }
  for (const child of children) {
    if (
      child !== undefined &&
      child !== null &&
      child !== false &&
      child !== ""
    ) {
      node.append(child);
    }
  }
  return node;
}

const itemState = new MagnetItemState();
const { items, selected } = itemState;
const PAGE_SIZE = 200;
const BATCH_SIZE = 500;
let currentPage = 1;
let cursorStack = [null];
let nextCursor = null;
let serverTotal = null;
let serverCounts = null;
let serverPaged = false;
let serverFiltered = false;
let itemsLoading = false;
let itemsLoadedOnce = false;
let itemsSyncPending = true;
let pageNavInFlight = false;
let deferredItemsRefreshDelay = null;
let itemsClearedEpoch = 0;
let wsMutationSeq = 0;
const inFlightWsAddedBySeq = new Map();

function trackInFlightWsHash(hash) {
  if (!hash) return;
  wsMutationSeq += 1;
  if (inFlightWsAddedBySeq.size === 0) return;
  for (const set of inFlightWsAddedBySeq.values()) {
    set.add(hash);
  }
}

function untrackInFlightWsHash(hash) {
  if (!hash) return;
  wsMutationSeq += 1;
  if (inFlightWsAddedBySeq.size === 0) return;
  for (const set of inFlightWsAddedBySeq.values()) {
    set.delete(hash);
  }
}

const apiClient = new MagnetApiClient({
  onUnauthorized: (error) => handleUnauthorized(error),
  onNetworkError: (error) => handleNetworkFailure(error),
});

let ws = null;
let wsAuthed = false;
let wsHelloReceived = false;
let wsHasSeenHello = false;
let wsPreAuthFailures = 0;
let wsReconnectHalted = false;
let wsRateLimitedUntil = 0;
let wsRateLimitTimer = null;
let heartbeatTimer = null;
let wsHeartbeatMisses = 0;
let wsReconnectBackoffTimer = null;
let wsWasConnected = false;
let wsReconnectSynced = false;
let wsLastMessageAt = 0;
let progressResetTimer = null;
let renderTableRafId = null;
let renderJobsRafId = null;
let searchFetchTimer = null;
let itemsRefreshTimer = null;
let itemsRefreshDeadline = 0;
const ITEMS_REFRESH_MAX_WAIT_MS = 1000;
const WS_RATE_LIMIT_COOLDOWN_MS = 60000;
const WS_PREAUTH_PROBE_THRESHOLD = 3;
const WS_PREAUTH_HALT_THRESHOLD = 5;
const writeActionsInFlight = new Set();

/* 访问状态唯一事实源（N23：浏览器零密钥，由 /api/auth 回答 trusted / readonly / unknown） */
let auth = {
  probe: "idle",
  mode: null,
  trusted: false,
  write: null,
  keyState: "unknown",
  reason: "",
};
let statusSnapshotOk = null;
let lastAuthCode = "";
let itemsRequestSeq = 0;
let statusRequestSeq = 0;
let statusInFlight = null;
let authProbeSeq = 0;
let clearBusy = false;

const ingest = {
  jobs: new Map(),
  events: [],
  lastEventAt: "",
  batchJobId: "",
  batchDismissed: false,
  crawlActive: false,
  activeJobIds: new Set(),
};

function initIcons(root = document) {
  root.querySelectorAll("i[data-lucide]").forEach((icon) => {
    icon.className = "icon-glyph";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = ICON_SYMBOLS[icon.dataset.lucide] || "•";
  });
}

/* ---- 磁场 Canvas 动画：仅脉冲期间运行 rAF，静止态 0 FPS 零唤醒省电 ---- */
let fieldAnimId = null;
let fieldPulseEnergy = 0;
let fieldBreathPhase = 0;
const fieldReducedMotion = window.matchMedia(
  "(prefers-reduced-motion: reduce)"
).matches;
const fieldCanvas = $("fieldCanvas");
const fieldCtx = fieldCanvas?.getContext("2d");

function drawFieldFrame() {
  if (!fieldCtx) return;
  const w = fieldCanvas.width;
  const h = fieldCanvas.height;
  fieldCtx.clearRect(0, 0, w, h);
  const pulse = fieldPulseEnergy * 0.5;
  fieldCtx.globalAlpha = Math.min(1, 0.45 + pulse);
  for (let i = 0; i < FIELD_LINES.length; i += 1) {
    const l = FIELD_LINES[i];
    const offset =
      Math.sin(fieldBreathPhase + i * 1.3) * (0.6 + fieldPulseEnergy * 2);
    fieldCtx.beginPath();
    fieldCtx.moveTo(8, l.y0 + offset);
    fieldCtx.quadraticCurveTo(
      w / 2,
      l.cpY + offset * 1.5,
      w - 8,
      l.y1 + offset
    );
    fieldCtx.strokeStyle =
      i % 2 === 0
        ? `rgba(124,111,240,${0.3 + pulse * 0.4})`
        : `rgba(20,201,201,${0.25 + pulse * 0.35})`;
    fieldCtx.lineWidth = i === 2 ? 1.2 : 0.8;
    fieldCtx.stroke();
  }
}

function stopFieldAnimation() {
  if (fieldAnimId) {
    cancelAnimationFrame(fieldAnimId);
    fieldAnimId = null;
  }
}

function startFieldAnimation() {
  if (!fieldCtx || fieldReducedMotion || document.hidden || fieldAnimId) return;
  const step = () => {
    if (document.hidden || fieldPulseEnergy <= 0.001) {
      fieldPulseEnergy = 0;
      drawFieldFrame();
      fieldAnimId = null;
      return;
    }
    fieldBreathPhase = (fieldBreathPhase + 0.06) % (Math.PI * 2);
    fieldPulseEnergy = Math.max(0, fieldPulseEnergy - 0.015);
    drawFieldFrame();
    fieldAnimId = requestAnimationFrame(step);
  };
  fieldAnimId = requestAnimationFrame(step);
}

function fieldPulse(intensity = 1) {
  fieldPulseEnergy = Math.min(1, fieldPulseEnergy + 0.35 * intensity);
  startFieldAnimation();
}

if (fieldReducedMotion) {
  if (fieldCanvas) fieldCanvas.style.display = "none";
} else {
  drawFieldFrame();
}

/* ---- WebSocket 实时通道 ---- */
function wsSocketUrl() {
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  // boot() 已走 /api/items 分页拉首屏，WS 带 ?init=none 避免重复推送 500 条快照。
  return `${protocol}//${location.host}/ws?init=none`;
}

function sendWsAuth(sock) {
  try {
    sock.send(JSON.stringify({ type: "auth" }));
  } catch (error) {
    addLog(`实时通道订阅失败：${error.message}`, "error");
  }
}

function teardownWsTimers() {
  clearInterval(heartbeatTimer);
  heartbeatTimer = null;
  clearTimeout(wsReconnectBackoffTimer);
  wsReconnectBackoffTimer = null;
}

function clearWsRateLimitTimer() {
  clearTimeout(wsRateLimitTimer);
  wsRateLimitTimer = null;
}

function markReadOnly(keyState = "missing") {
  auth.mode = "strict";
  auth.trusted = false;
  auth.write = false;
  auth.probe = "ok";
  auth.keyState = keyState;
  auth.reason = "strict_mode";
  renderAuthState();
}

function connectWS() {
  teardownWsTimers();
  clearWsRateLimitTimer();
  if (authMode() === "readonly") {
    setRealtimeReadOnly();
    return;
  }
  setWsState("checking", "连接中");
  const RWS = window.ReconnectingWebSocket;
  const sock =
    typeof RWS === "function"
      ? new RWS(wsSocketUrl, [], {
          WebSocket: window.WebSocket,
          maxEnqueuedMessages: 0,
          connectionTimeout: 10000,
          minUptime: 15000,
          minReconnectionDelay: 2000,
          maxReconnectionDelay: 30000,
          shouldReconnectOnClose: (event) => {
            const code = Number(event?.code || 0);
            return code !== 4401 && code !== 4403 && code !== 4429;
          },
        })
      : new window.WebSocket(wsSocketUrl());
  ws = sock;
  wsAuthed = false;
  wsHelloReceived = false;

  const onOpen = () => {
    if (ws !== sock) return;
    clearTimeout(wsReconnectBackoffTimer);
    wsReconnectBackoffTimer = null;
    wsLastMessageAt = Date.now();
    wsAuthed = false;
    wsHelloReceived = false;
    wsReconnectSynced = false;
    sendWsAuth(sock);
    clearInterval(heartbeatTimer);
    heartbeatTimer = setInterval(() => {
      if (ws === sock && sock.readyState === WebSocket.OPEN && wsAuthed) {
        sock.send("ping");
      }
    }, 30000);
  };

  const onMessage = (event) => {
    if (ws !== sock) return;
    wsLastMessageAt = Date.now();
    wsHeartbeatMisses = 0;
    if (event.data === "pong") return;
    try {
      handleMsg(JSON.parse(event.data));
    } catch (error) {
      addLog(`事件解析失败: ${error.message}`, "error");
    }
  };

  const onClose = (event) => {
    teardownWsTimers();
    wsAuthed = false;
    wsReconnectSynced = false;
    if (ws !== sock) return;
    const code = Number(event?.code || 0);
    const reason = String(event?.reason || "");
    const hadHello = wsHelloReceived;
    wsHelloReceived = false;
    if (code === 4401 || code === 4403 || code === 4429) {
      ws = null;
      try {
        sock.close(
          code,
          reason ||
            (code === 4401
              ? "readonly"
              : code === 4429
                ? "auth_rate_limited"
                : "forbidden")
        );
      } catch {
        /* 已关闭 */
      }
      if (code === 4401) {
        markReadOnly(reason === "api_key_invalid" ? "invalid" : "missing");
        setRealtimeReadOnly();
        notifyAuthBlocked("实时事件");
      } else if (code === 4429) {
        wsRateLimitedUntil = Date.now() + WS_RATE_LIMIT_COOLDOWN_MS;
        clearWsRateLimitTimer();
        wsRateLimitTimer = setTimeout(() => {
          wsRateLimitTimer = null;
          wsRateLimitedUntil = 0;
          syncRealtimeChannel();
        }, WS_RATE_LIMIT_COOLDOWN_MS);
        setWsState("offline", "鉴权受限 · 稍后重试");
        addLog(
          "实时通道鉴权触发限流（4429），已停止高频重连并刷新访问状态",
          "warn"
        );
        loadAuthState();
      } else {
        auth.trusted = false;
        auth.write = false;
        auth.probe = "ok";
        auth.reason =
          reason === "cross_origin" || reason === "untrusted_host"
            ? reason
            : "untrusted_host";
        renderAuthState();
        setRealtimeReadOnly();
        addLog(
          auth.reason === "cross_origin"
            ? "实时通道被服务端拒绝（4403 cross_origin）：请检查浏览器来源与反代 Origin / CORS_ALLOWED_ORIGINS 配置"
            : "实时通道被服务端拒绝（4403 untrusted_host）：当前访问 Host 不在允许列表，请检查 TRUSTED_HOSTS / TRUSTED_PROXY_IPS 配置",
          "error"
        );
      }
      return;
    }
    if (!hadHello) {
      wsPreAuthFailures += 1;
      if (wsPreAuthFailures >= WS_PREAUTH_HALT_THRESHOLD) {
        wsReconnectHalted = true;
        ws = null;
        try {
          sock.close(4003, "pre_auth_failed");
        } catch {
          /* 已关闭 */
        }
        const proxyHint =
          "实时通道连续握手失败，已停止自动重连（若经反向代理访问，请检查 TRUSTED_PROXY_IPS / TRUSTED_HOSTS 配置）";
        console.warn(proxyHint);
        setWsState("offline", "连接受阻 · 检查反代配置");
        const detail = $("wsDetail");
        if (detail)
          detail.textContent =
            "请检查反代 TRUSTED_PROXY_IPS / TRUSTED_HOSTS 配置";
        const chip = $("wsChip");
        if (chip) chip.title = proxyHint;
        addLog(proxyHint, "error");
        loadAuthState();
        return;
      }
      if (wsPreAuthFailures === WS_PREAUTH_PROBE_THRESHOLD) {
        loadAuthState();
      }
    }
    setWsState("offline", "重连中");
  };

  if (typeof sock.addEventListener === "function") {
    sock.addEventListener("open", onOpen);
    sock.addEventListener("message", onMessage);
    sock.addEventListener("close", onClose);
  } else {
    sock.onopen = onOpen;
    sock.onmessage = onMessage;
    sock.onclose = onClose;
  }
}

function setWsState(state, label) {
  const dotState = state === "locked" ? "offline" : state;
  $("dotWs").className = `dot ${dotState}`;
  $("wsDetailDot").className = `dot ${dotState}`;
  $("wsStatus").textContent = label;
  $("wsDetail").textContent = label;
  const chip = $("wsChip");
  if (chip) chip.title = label;
}

function watchWs() {
  if (document.hidden) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  if (wsReconnectBackoffTimer !== null) return;
  if (Date.now() - wsLastMessageAt <= 75000) return;
  const sock = ws;
  clearInterval(heartbeatTimer);
  heartbeatTimer = null;
  wsAuthed = false;
  wsHeartbeatMisses += 1;
  setWsState("checking", "重连中");
  addLog("实时通道 75 秒无响应，重新连接", "warn");
  const delay = Math.min(30000, 1000 * Math.pow(2, wsHeartbeatMisses - 1));
  wsReconnectBackoffTimer = setTimeout(() => {
    wsReconnectBackoffTimer = null;
    if (ws !== sock) return;
    try {
      if (typeof sock.reconnect === "function")
        sock.reconnect(4000, "heartbeat timeout");
      else sock.close(4000, "heartbeat timeout");
    } catch {
      /* 忽略 */
    }
  }, delay);
}

function isStaleEvent(msg) {
  return itemState.isStaleEvent(msg);
}

function recordEventVersion(msg) {
  itemState.recordEventVersion(msg);
}

function handleMsg(msg) {
  switch (msg.type) {
    case "hello": {
      const reconnected = wsWasConnected || wsHasSeenHello;
      wsAuthed = true;
      wsHelloReceived = true;
      wsHasSeenHello = true;
      wsPreAuthFailures = 0;
      wsReconnectHalted = false;
      wsHeartbeatMisses = 0;
      if (typeof msg.mode === "string") auth.mode = msg.mode;
      setWsState("online", "已连接");
      renderAuthState();
      if (reconnected) {
        wsReconnectSynced = true;
        itemsSyncPending = true;
        if (serverPaged && currentPage > 1) {
          resetPage();
        }
        checkStatus({ force: true });
        loadItems();
      }
      break;
    }
    case "init": {
      fieldPulse(0.5);
      wsAuthed = true;
      wsHelloReceived = true;
      wsPreAuthFailures = 0;
      wsReconnectHalted = false;
      wsHeartbeatMisses = 0;
      const reconnected = wsWasConnected;
      wsWasConnected = true;
      if (reconnected) {
        if (!serverPaged) {
          itemState.reset(msg.items || [], { keepSelection: true });
          renderTable();
        }
        setWsState("online", "已连接");
        addLog("实时数据已重新同步", "info");
        if (!wsReconnectSynced) {
          wsReconnectSynced = true;
          itemsSyncPending = true;
          if (serverPaged && currentPage > 1) {
            resetPage();
          }
          checkStatus({ force: true });
          loadItems();
        }
      } else {
        if (!serverPaged && !serverFiltered) {
          serverTotal = null;
          serverCounts = null;
          serverFiltered = false;
          nextCursor = null;
          cursorStack = [null];
          itemState.reset(msg.items || [], { keepSelection: true });
          resetPage();
        }
        renderTable();
        setWsState("online", "已连接");
        addLog("实时数据已同步", "info");
      }
      break;
    }
    case "init_page":
      if (!serverPaged && !serverFiltered) {
        itemState.upsertMany(msg.items || []);
        scheduleRenderTable();
      }
      break;
    case "init_done": {
      const wasConnected = wsWasConnected;
      wsWasConnected = true;
      if (msg.skipped) {
        addLog("实时通道已就绪", "info");
        if (
          !wasConnected &&
          !itemsLoading &&
          (!itemsLoadedOnce || itemsSyncPending)
        ) {
          scheduleItemsRefresh(0);
        }
        break;
      }
      if (msg.truncated) {
        serverPaged = true;
        if (Number.isFinite(Number(msg.total))) serverTotal = Number(msg.total);
        scheduleItemsRefresh(0);
      }
      addLog(`实时数据已全部同步（${msg.total || items.size} 条）`, "info");
      break;
    }
    case "crawl_start":
      fieldPulse(0.6);
      ingest.crawlActive = true;
      setProgress(10);
      setCrawling(true);
      addLog(`开始爬取 ${shortUrl(msg.url)}`, "info");
      break;
    case "crawl_progress":
      addLog(
        `${msg.msg || "处理中"}${msg.url ? ` · ${shortUrl(msg.url)}` : ""}`
      );
      break;
    case "magnet_found":
      fieldPulse(0.8);
      if (msg.item) {
        if (msg.item.hash) trackInFlightWsHash(msg.item.hash);
        if (serverPaged || serverFiltered) {
          addLog(`发现 ${msg.item.name}`, "found");
          scheduleItemsRefresh(300);
        } else if (itemState.upsert(msg.item)) {
          scheduleRenderTable();
          addLog(`发现 ${msg.item.name}`, "found");
        }
      }
      setProgress(Math.min(90, 10 + items.size));
      break;
    case "store_changed":
      if (msg.item) {
        if (msg.item.hash) trackInFlightWsHash(msg.item.hash);
        const prev = items.get(msg.item.hash);
        const wasMatched = prev ? itemState.matches(prev) : false;
        const membershipChanged =
          !prev ||
          prev.status !== msg.item.status ||
          prev.category !== msg.item.category;
        if (serverPaged || serverFiltered) {
          if (prev && itemState.upsert(msg.item)) {
            if (!patchRow(msg.item)) scheduleRenderTable();
          }
          if (membershipChanged) scheduleItemsRefresh(500);
        } else if (itemState.upsert(msg.item)) {
          const nowMatched = itemState.matches(msg.item);
          if (wasMatched && nowMatched && patchRow(msg.item)) break;
          scheduleRenderTable();
        }
      }
      break;
    case "items_batch_changed": {
      const batch = Array.isArray(msg.items) ? msg.items : [];
      for (const it of batch) {
        if (it && it.hash) trackInFlightWsHash(it.hash);
      }
      if (msg.kind === "magnet_found" && batch.length > 0) {
        fieldPulse(0.8);
        addLog(`发现 ${batch.length} 个资源`, "found");
        setProgress(Math.min(90, 10 + items.size + batch.length));
      }
      if (serverPaged || serverFiltered) {
        let needsRender = false;
        for (const it of batch) {
          if (it && it.hash && items.has(it.hash) && itemState.upsert(it)) {
            if (!patchRow(it)) needsRender = true;
          }
        }
        if (needsRender) scheduleRenderTable();
        scheduleItemsRefresh(400);
      } else if (itemState.upsertMany(batch) > 0) {
        scheduleRenderTable();
      }
      break;
    }
    case "item_removed":
      if (msg.hash) {
        untrackInFlightWsHash(msg.hash);
        const parsedRemovedTs = msg.removed_at
          ? itemState.parseTime(msg.removed_at)
          : NaN;
        const removedTs =
          Number.isFinite(parsedRemovedTs) && parsedRemovedTs > 0
            ? parsedRemovedTs
            : Date.now();
        const removed = itemState.remove(msg.hash, removedTs);
        if (removed || serverPaged || serverFiltered) {
          scheduleRenderTable();
          addLog("资源记录已删除（下载中心队列未动）", "info");
          if (serverPaged || serverFiltered) scheduleItemsRefresh(300);
        }
      }
      break;
    case "classify_start":
      addLog(`正在分类 ${msg.count || 0} 个资源`, "info");
      break;
    case "classify_done": {
      const existing = items.get(msg.hash);
      if (existing && !isStaleEvent(msg)) {
        const prevCat = existing.category;
        const prevStatus = existing.status;
        existing.category = msg.category;
        if (typeof msg.status === "string" && msg.status)
          existing.status = msg.status;
        const incomingVer = MagnetItemState.parseVersion(msg.version);
        if (incomingVer >= 0) existing.version = incomingVer;
        if (typeof msg.updated_at === "string" && msg.updated_at) {
          existing.updated_at = msg.updated_at;
        }
        recordEventVersion(msg);
        itemState.reindex(existing);
        const changed =
          prevCat !== existing.category || prevStatus !== existing.status;
        if (changed && (serverPaged || serverFiltered))
          scheduleItemsRefresh(500);
        if ((!changed || !hasActiveFilter()) && patchRow(existing)) break;
        scheduleRenderTable();
      }
      break;
    }
    case "classify_all_done":
      addLog("分类完成", "found");
      loadCategories();
      if (serverPaged || serverFiltered) scheduleItemsRefresh(250);
      break;
    case "crawl_done":
      fieldPulse(1);
      ingest.crawlActive = false;
      setProgress(100);
      scheduleProgressReset(900);
      setCrawling(false);
      addLog(`爬取完成，共 ${msg.total || 0} 个资源`, "found");
      toast("采集任务已完成", "success", { key: "crawl:done" });
      break;
    case "download_start":
      addLog(
        `发送到下载中心 · ${(items.get(msg.hash) || {}).name || msg.hash}`,
        "info"
      );
      break;
    case "download_result": {
      const item = items.get(msg.hash);
      if (item && !isStaleEvent(msg)) {
        const prevStatus = item.status;
        item.status = msg.status;
        if (msg.error_msg !== undefined) item.error_msg = msg.error_msg;
        if (msg.progress !== undefined) item.progress = msg.progress;
        if (msg.torrent_state !== undefined)
          item.torrent_state = msg.torrent_state;
        const incomingVer = MagnetItemState.parseVersion(msg.version);
        if (incomingVer >= 0) item.version = incomingVer;
        if (typeof msg.updated_at === "string" && msg.updated_at) {
          item.updated_at = msg.updated_at;
        }
        recordEventVersion(msg);
        itemState.reindex(item);
        if (prevStatus !== item.status && (serverPaged || serverFiltered)) {
          scheduleItemsRefresh(500);
        }
        if (
          (prevStatus === item.status || itemState.statusFilter === "all") &&
          patchRow(item)
        ) {
          logDownloadState(item, msg);
          break;
        }
        scheduleRenderTable();
        logDownloadState(item, msg);
      }
      break;
    }
    case "items_cleared":
      itemsClearedEpoch += 1;
      itemsRequestSeq += 1;
      inFlightWsAddedBySeq.clear();
      cancelItemsRefresh();
      clearTimeout(searchFetchTimer);
      serverTotal = 0;
      serverCounts = null;
      serverPaged = false;
      serverFiltered = false;
      itemState.clear();
      resetPage();
      renderTable();
      loadCategories();
      addLog(
        Number(msg.count) > 0
          ? `资源库已清空（${msg.count} 条）`
          : "资源库已清空",
        "warn"
      );
      if (ingest.crawlActive) {
        itemsSyncPending = true;
        scheduleItemsRefresh(300);
      }
      break;
    case "crawl_error": {
      setCrawling(false);
      ingest.crawlActive = false;
      setProgress(0);
      const crawlErr =
        typeof msg.msg === "string"
          ? msg.msg
          : msg.message || msg.error || "爬取失败";
      reportError(
        {
          message: crawlErr,
          hint: msg.hint || "",
          code: msg.code || "crawl_error",
        },
        { context: "采集失败", key: "ws:crawl_error" }
      );
      break;
    }
    case "error":
      setCrawling(false);
      reportError(
        {
          message: msg.msg || msg.message || "发生未知错误",
          hint: msg.hint || "",
          code: msg.code || "ws_error",
        },
        { context: "实时通道报告错误", key: "ws:error" }
      );
      break;
    case "job_updated":
      applyJobUpdate(msg);
      break;
    case "ingest_received":
      receiveIngestEvent(msg);
      break;
  }
}

/* ---- 配置与写入动作 ---- */
async function loadConfig() {
  loadTrackerSettings();
  if (authMode() === "readonly") {
    const reasonCopy = AUTH_REASON_COPY[auth.reason];
    setConfigResult(
      reasonCopy ? reasonCopy.text : "只读模式：连接配置需要授权后读取",
      "muted",
      reasonCopy
        ? reasonCopy.hint
        : "只读浏览不受影响；配置本身保存在 NAS 服务端。"
    );
    return;
  }
  try {
    const data = await apiClient.fetch("/api/config");
    const hostInput = $("cfgHost");
    hostInput.value = data.aria2_rpc_url || "";
    hostInput.placeholder = data.aria2_rpc_url ? "" : "http://NAS:6800/jsonrpc";
    $("cfgPath").value = data.aria2_save_path || "";
    const passwordInput = $("cfgPass");
    passwordInput.value = "";
    passwordInput.placeholder = data.aria2_secret_configured
      ? "已保存密钥，留空保持不变"
      : "请输入桥接 RPC 密钥";
    setConfigResult(
      "已读取 NAS 上的当前配置；密钥仅保存在服务端，不会回显",
      ""
    );
  } catch (error) {
    if (error && error.status === 401) {
      setConfigResult(
        "只读模式：连接配置需要授权后读取",
        "muted",
        "只读浏览不受影响；配置本身保存在 NAS 服务端。"
      );
    } else {
      reportError(error, { context: "读取连接设置失败", key: "config:load" });
      setConfigResult(error.message, "error", error.hint || "");
    }
  }
}

async function runWriteAction(
  actionKey,
  button,
  busyLabel,
  fn,
  { actionLabel = "", onAuthBlocked = null } = {}
) {
  if (writeActionsInFlight.has(actionKey)) return false;
  writeActionsInFlight.add(actionKey);
  if (button) setButtonBusy(button, true, busyLabel);
  try {
    if (!(await ensureWriteAuth(actionLabel || busyLabel))) {
      if (typeof onAuthBlocked === "function") onAuthBlocked();
      return false;
    }
    await fn();
    return true;
  } finally {
    if (button) setButtonBusy(button, false);
    writeActionsInFlight.delete(actionKey);
    applyAuthControls();
  }
}

function chunkArray(list, size = BATCH_SIZE) {
  const chunks = [];
  for (let i = 0; i < list.length; i += size)
    chunks.push(list.slice(i, i + size));
  return chunks;
}

const trackerController = window.MagnetTrackerUI?.createTrackerController({
  apiClient,
  ensureWriteAuth,
  setButtonBusy,
  reportError,
  addLog,
  isReadOnly: () => authMode() === "readonly",
});

const loadTrackerSettings = () =>
  trackerController?.load() ?? Promise.resolve(false);
const saveTrackerSettings = () =>
  trackerController?.save() ?? Promise.resolve(false);
const refreshTrackers = () =>
  trackerController?.refresh() ?? Promise.resolve(false);

async function saveConfig() {
  await runWriteAction(
    "save-config",
    $("saveConfigBtn"),
    "连接中",
    async () => {
      try {
        const payload = {
          aria2_rpc_url: $("cfgHost").value.trim(),
          aria2_save_path: $("cfgPath").value.trim(),
        };
        const password = $("cfgPass").value;
        if (password) payload.aria2_secret = password;
        const data = await apiClient.fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          timeoutMs: 15000,
          body: JSON.stringify(payload),
        });
        if (data && data.connected === false) {
          throw new MagnetApiClient.ApiError({
            status: 0,
            code: "qbit_unreachable",
            detail: "连不上飞牛下载中心，配置没有保存",
            hint: "检查桥接和下载中心是否在运行、RPC 地址是否正确（例如 http://NAS:6800/jsonrpc）、RPC 密钥是否匹配；保存成功后页面会自动刷新。",
          });
        }
        setConfigResult(
          password ? "连接成功，配置已保存" : "连接成功，已保留原密钥",
          "success"
        );
        if (password) {
          const passwordInput = $("cfgPass");
          if (passwordInput) {
            passwordInput.value = "";
            passwordInput.placeholder = "已保存密钥，留空保持不变";
          }
        }
        lastAuthCode = "";
        toast("飞牛下载中心配置已保存", "success", { key: "config:save" });
        loadAuthState();
        checkStatus({ force: true });
      } catch (error) {
        if (error && error.status === 401) {
          notifyAuthBlocked("保存连接设置");
          setConfigResult(
            "配置没有保存：这台设备没有写权限",
            "muted",
            "NAS 当前要求 API Key（严格模式）。只读浏览不受影响。"
          );
        } else {
          setConfigResult(error.message, "error", error.hint || "");
          reportError(error, {
            context: "保存连接设置失败",
            key: "config:save",
          });
        }
      }
    },
    {
      actionLabel: "保存连接设置",
      onAuthBlocked: () =>
        setConfigResult(
          "配置没有保存：这台设备当前只读",
          "muted",
          "只读浏览不受影响；这台设备没有写权限（NAS 要求 API Key）。"
        ),
    }
  );
}

function setConfigResult(message, state = "", hint = "") {
  const result = $("cfgResult");
  const title = $("cfgResultText");
  const detail = $("cfgHint");
  if (title) title.textContent = message;
  else result.textContent = message;
  if (detail) {
    detail.textContent = hint || "";
    detail.hidden = !hint;
  }
  result.className = `connection-result ${state}`;
  result.title = hint ? `${message} · ${hint}` : message;
  $("configDot").className =
    `dot ${state === "success" ? "online" : state === "error" ? "offline" : "checking"}`;
}

async function startCrawl() {
  const urlInput = $("urlInput");
  const url = urlInput.value.trim();
  if (!url) {
    toast("请输入目标网址", "error", { key: "crawl:url-empty" });
    urlInput.focus();
    return;
  }
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol)) throw new Error();
  } catch {
    toast("请输入有效的 HTTP 或 HTTPS 网址", "error", {
      key: "crawl:url-invalid",
    });
    urlInput.focus();
    return;
  }
  await runWriteAction(
    "start-crawl",
    $("crawlBtn"),
    "提交中",
    async () => {
      try {
        const data = await apiClient.fetch("/api/crawl", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, depth: Number($("depthSelect").value) }),
        });
        addLog(
          `${data?.item_id ? "种子已导入资源库" : "采集任务已排队"} · ${shortUrl(url)}`,
          "info"
        );
        if (data?.reason) addLog(`任务提示：${data.reason}`, "warn");
        urlInput.value = "";
        checkStatus();
      } catch (error) {
        reportError(error, { context: "提交采集任务失败", key: "crawl:start" });
      }
    },
    { actionLabel: "提交采集任务" }
  );
}

async function importTorrent() {
  const fileInput = $("torrentFile");
  const urlInput = $("torrentUrl");
  const file = fileInput.files[0];
  const url = urlInput.value.trim();
  if (Boolean(file) === Boolean(url)) {
    toast("请选择一个种子文件，或填写一条种子直链", "error");
    return;
  }
  if (file && file.size > 4 * 1024 * 1024) {
    toast("种子文件超过 4 MiB 限制", "error");
    return;
  }
  if (url && !urlInput.reportValidity()) return;
  await runWriteAction(
    "import-torrent",
    $("torrentBtn"),
    "导入中",
    async () => {
      try {
        const query = new URLSearchParams({ auto_download: "true" });
        if (url) query.set("url", url);
        const result = await apiClient.fetch(
          `/api/v1/ingest/torrent?${query}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/x-bittorrent" },
            timeoutMs: 60000,
            body: file || undefined,
          }
        );
        const dl = result?.download;
        if (dl && dl.status === "error") {
          reportError(
            {
              message: `种子已导入资源库，但提交下载失败：${dl.reason || "下载中心受理失败"}`,
              code: "torrent_download_failed",
            },
            { context: "导入种子下载失败", key: "torrent:download-error" }
          );
        } else {
          const started = Boolean(dl && dl.count > 0);
          const message = started
            ? "种子已导入，下载处理中；分类与下载中心受理结果请查看列表"
            : "种子已在资源库；下载已跳过，请查看任务状态";
          addLog(message, started ? "info" : "warn");
          toast(message, started ? "success" : "error");
        }
        fileInput.value = "";
        urlInput.value = "";
        checkStatus();
      } catch (error) {
        reportError(error, { context: "导入种子失败", key: "torrent:import" });
      }
    },
    { actionLabel: "导入并下载" }
  );
}

async function downloadSelected() {
  if (!selected.size) return;
  const hashes = [...selected];
  await runWriteAction(
    "download-selected",
    $("dlBtn"),
    "发送中",
    async () => {
      try {
        let totalCount = 0;
        let totalSkipped = 0;
        for (const chunk of chunkArray(hashes, BATCH_SIZE)) {
          const result = await apiClient.fetch("/api/download", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ hashes: chunk }),
          });
          totalCount += Number(result.count || 0);
          totalSkipped += Number(result.skipped || 0);
        }
        if (!totalCount) {
          addLog(
            `没有可提交的下载任务（${totalSkipped || hashes.length} 个条目已在队列或状态不允许）`,
            "warn"
          );
          toast("没有可提交的下载任务", "error", { key: "download:none" });
        } else {
          const skippedNote = totalSkipped
            ? `，${totalSkipped} 个已在队列跳过`
            : "";
          addLog(`已提交 ${totalCount} 个下载任务${skippedNote}`, "info");
          toast("下载任务已提交", "success", { key: "download:submitted" });
        }
      } catch (error) {
        reportError(error, {
          context: "提交下载失败",
          key: "download:selected",
        });
      } finally {
        updateCounts();
      }
    },
    { actionLabel: "下载" }
  );
}

function currentServerFilter() {
  const filter = {};
  if (itemState.category && itemState.category !== "all")
    filter.category = itemState.category;
  if (itemState.statusFilter && itemState.statusFilter !== "all") {
    filter.status_bucket = itemState.statusFilter;
  }
  if (itemState.query) filter.q = itemState.query;
  return filter;
}

async function reclassifySelected() {
  const useFilter = !selected.size && (serverPaged || serverFiltered);
  const visible = !selected.size && !useFilter ? visibleItems() : [];
  const hashes = selected.size
    ? [...selected]
    : useFilter
      ? []
      : visible
          .filter((item) => !item.category_locked)
          .map((item) => item.hash);
  if (!useFilter && !hashes.length) {
    if (!selected.size && visible.length > 0) {
      addLog(
        "当前列表中的资源均已锁定分类，如需强制重分类请先勾选目标条目",
        "info"
      );
    }
    return;
  }
  await runWriteAction(
    "reclassify-selected",
    $("classifyBtn"),
    "分类中",
    async () => {
      try {
        if (useFilter) {
          await apiClient.fetch("/api/reclassify", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ filter: currentServerFilter() }),
          });
          addLog("已提交当前筛选条件的批量重分类任务", "info");
        } else {
          for (const chunk of chunkArray(hashes, BATCH_SIZE)) {
            await apiClient.fetch("/api/reclassify", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ hashes: chunk }),
            });
          }
          addLog(`已提交 ${hashes.length} 个分类任务`, "info");
        }
      } catch (error) {
        reportError(error, {
          context: "提交重新分类失败",
          key: "reclassify:selected",
        });
      }
    },
    { actionLabel: "重新分类" }
  );
}

function hasActiveFilter() {
  return Boolean(
    (itemState.category && itemState.category !== "all") ||
    (itemState.statusFilter && itemState.statusFilter !== "all") ||
    itemState.query
  );
}

function activeCounts() {
  if ((serverPaged || serverFiltered) && serverCounts) return serverCounts;
  return itemState.counts();
}

/* ---- 清空资源库 ---- */
function openClearDialog() {
  if (!canWriteNow()) {
    ensureWriteAuth("清空资源库");
    return;
  }
  const counts = activeCounts();
  const total = counts.all;
  if (!total) {
    toast("资源库已经是空的", "info", { key: "clear:empty" });
    return;
  }
  $("clearCount").textContent = String(total);
  $("clearBreakdown").textContent =
    `已完成 ${counts.done} · 已暂停 ${counts.paused} · 进行中 ${counts.active + counts.waiting} · 失败 ${counts.failed}` +
    (counts.skipped ? ` · 已跳过 ${counts.skipped}` : "") +
    (counts.unknown ? ` · 未知状态 ${counts.unknown}` : "");
  $("clearConfirmCheck").checked = false;
  const confirm = $("clearConfirmBtn");
  confirm.disabled = true;
  confirm.textContent = `清空全部 ${total} 条`;
  const errEl = $("clearError");
  errEl.hidden = true;
  errEl.textContent = "";
  $("clearDialog").showModal();
}

function closeClearDialog() {
  const dialog = $("clearDialog");
  if (dialog.open) dialog.close();
  const check = $("clearConfirmCheck");
  if (check) check.checked = false;
  const confirm = $("clearConfirmBtn");
  if (confirm) confirm.disabled = true;
}

function syncClearConfirm() {
  const confirm = $("clearConfirmBtn");
  const total = activeCounts().all;
  confirm.disabled = !$("clearConfirmCheck").checked || clearBusy;
  confirm.textContent = clearBusy ? "清空中…" : `清空全部 ${total} 条`;
}

async function clearAll() {
  if (!$("clearConfirmCheck").checked || clearBusy) return;
  const total = activeCounts().all;
  clearBusy = true;
  syncClearConfirm();
  const errorBox = $("clearError");
  errorBox.hidden = true;
  try {
    if (!(await ensureWriteAuth("清空资源库"))) {
      errorBox.hidden = false;
      errorBox.textContent = "这台设备当前只读：清空操作未执行。";
      return;
    }
    const beforeEpoch = itemsClearedEpoch;
    await apiClient.fetch("/api/items?scope=all", { method: "DELETE" });
    if (itemsClearedEpoch === beforeEpoch) {
      itemsRequestSeq += 1;
      inFlightWsAddedBySeq.clear();
      cancelItemsRefresh();
      clearTimeout(searchFetchTimer);
      serverTotal = 0;
      serverCounts = null;
      serverPaged = false;
      serverFiltered = false;
      itemState.clear();
      resetPage();
      renderTable();
    } else {
      renderTable();
    }
    loadCategories();
    closeClearDialog();
    toast(`已清空 ${total} 条资源记录`, "success", { key: "clear:done" });
    if (ingest.crawlActive) {
      itemsSyncPending = true;
      scheduleItemsRefresh(300);
    }
  } catch (error) {
    errorBox.hidden = false;
    errorBox.textContent = error.hint
      ? `${error.message}。${error.hint}`
      : error.message;
    reportError(error, { context: "清空资源库失败", key: "clear:failed" });
  } finally {
    clearBusy = false;
    syncClearConfirm();
  }
}

/* ---- 表格渲染与 O(1) 行内局部修补 ---- */
const STATUS_LABELS = {
  pending: "等待",
  classifying: "分类中",
  adding: "添加中",
  queued: "队列中",
  downloading: "下载中",
  paused: "已暂停",
  success: "完成",
  error: "失败",
  skipped: "已跳过",
};

const STATUS_TONES = {
  success: "done",
  paused: "paused",
  error: "failed",
  skipped: "muted",
  pending: "idle",
  classifying: "idle",
  adding: "running",
  queued: "running",
  downloading: "running",
};

const STATUS_FILTER_LABELS = {
  all: "全部",
  waiting: "待处理",
  active: "进行中",
  paused: "已暂停",
  done: "已完成",
  failed: "失败",
  skipped: "已跳过",
  unknown: "未知状态",
};

const SOURCE_KIND_LABELS = {
  mac_magnet: "Mac 磁力",
  mac_url: "Mac 网址",
  ui_magnet: "页面采集",
  ui_url: "页面采集",
  crawl: "页面采集",
};

function statusTone(status) {
  return !status ? "idle" : STATUS_TONES[status] || "muted";
}

function statusLabel(status) {
  return !status ? STATUS_LABELS.pending : STATUS_LABELS[status] || "未知状态";
}

function resultSentence(item) {
  const status = item.status || "pending";
  if (status === "pending")
    return item.category ? `已分类到「${item.category}」` : "待你点选";
  if (status === "classifying") return "正在分类";
  if (status === "adding") return "正在提交下载中心";
  if (status === "queued") return "已提交下载中心，排队中";
  if (status === "downloading") {
    const progress = Number(item.progress || 0);
    return `下载中${progress > 0 ? ` ${Math.round(progress)}%` : ""}`;
  }
  if (status === "paused") {
    return `在下载中心里点继续即可下载${item.torrent_state ? `（${item.torrent_state}）` : ""}`;
  }
  if (status === "success") return "已完成";
  if (status === "error") {
    return item.error_msg
      ? `失败：${item.error_msg}`
      : "失败，原因未记录——请按时间点查 NAS 日志";
  }
  if (status === "skipped") return "已跳过";
  return `未知状态「${status}」——界面还不认识这个值，已按中性显示`;
}

function sourceKindLabel(kind) {
  return SOURCE_KIND_LABELS[kind] || "未知来源";
}

function sourceKindClass(kind) {
  return !kind ? "unknown" : kind.startsWith("mac") ? "mac" : "crawl";
}

function visibleItems() {
  const rows = itemState.visible();
  if (serverPaged) return rows;
  return rows.sort((a, b) => {
    const ta = itemState.sortTimeOf(a);
    const tb = itemState.sortTimeOf(b);
    const fa = Number.isFinite(ta);
    const fb = Number.isFinite(tb);
    if (!fa && !fb) return 0;
    if (fa !== fb) return fb ? 1 : -1;
    if (tb !== ta) return tb - ta;
    const ua = itemState.versionOf(a);
    const ub = itemState.versionOf(b);
    const fua = Number.isFinite(ua);
    const fub = Number.isFinite(ub);
    if (fua && fub && ub !== ua) return ub - ua;
    if (fua !== fub) return fub ? 1 : -1;
    const ha = String(a.hash || "");
    const hb = String(b.hash || "");
    return hb < ha ? -1 : hb > ha ? 1 : 0;
  });
}

function currentPageRows(rows = visibleItems()) {
  if (serverPaged) return rows;
  const pages = pageCountOf(rows.length);
  const page = currentPage > pages ? pages : currentPage;
  const start = (page - 1) * PAGE_SIZE;
  return rows.slice(start, start + PAGE_SIZE);
}

function pageCountOf(total) {
  return Math.max(1, Math.ceil(total / PAGE_SIZE));
}

function resetPage() {
  currentPage = 1;
  cursorStack = [null];
  nextCursor = null;
}

function renderPagination(total) {
  const pager = $("pagination");
  if (!pager) return;
  const pages = pageCountOf(total);
  pager.hidden = total <= PAGE_SIZE && currentPage <= 1;
  if (pager.hidden) return;
  $("pageInfo").textContent =
    `第 ${currentPage} / ${pages} 页 · 共 ${total} 条`;
  $("prevPageBtn").disabled = itemsLoading || currentPage <= 1;
  $("nextPageBtn").disabled =
    itemsLoading || (serverPaged ? !nextCursor : currentPage >= pages);
}

async function goToPage(page) {
  if (serverPaged) {
    if (itemsLoading || pageNavInFlight || page === currentPage) return;
    let nextPage = currentPage;
    const nextStack = cursorStack.slice();
    let targetCursor = null;
    if (page < currentPage && currentPage > 1) {
      nextPage = currentPage - 1;
      targetCursor = nextStack[nextPage - 1] ?? null;
    } else if (page > currentPage && nextCursor) {
      targetCursor = nextCursor;
      nextPage = currentPage + 1;
      nextStack[nextPage - 1] = targetCursor;
    } else {
      return;
    }
    pageNavInFlight = true;
    deferredItemsRefreshDelay = null;
    try {
      const res = await loadItems({
        cursor: targetCursor,
        targetPage: nextPage,
        targetStack: nextStack,
      });
      if (res !== "ok") return;
      const shell = document.querySelector(".table-shell");
      if (shell) shell.scrollTop = 0;
    } finally {
      pageNavInFlight = false;
      const pendingDelay = deferredItemsRefreshDelay;
      deferredItemsRefreshDelay = null;
      if (pendingDelay !== null) {
        scheduleItemsRefresh(pendingDelay);
      }
    }
    return;
  }
  const next = Math.min(Math.max(1, page), pageCountOf(visibleItems().length));
  if (next === currentPage) return;
  currentPage = next;
  renderTable();
  const shell = document.querySelector(".table-shell");
  if (shell) shell.scrollTop = 0;
}

function scheduleRenderTable() {
  if (typeof requestAnimationFrame !== "function") {
    renderTable();
    return;
  }
  if (renderTableRafId !== null) return;
  renderTableRafId = requestAnimationFrame(() => {
    renderTableRafId = null;
    renderTable();
  });
}

function safeHttpUrl(raw) {
  const value = String(raw || "").trim();
  if (!value) return "";
  try {
    const parsed = new URL(value);
    if (parsed.protocol === "http:" || parsed.protocol === "https:")
      return parsed.href;
  } catch {
    /* 拒绝非 http(s) URL */
  }
  return "";
}

function safeCategoryClass(category) {
  const key = category || "pending";
  return BUILTIN_CATEGORIES.has(key) ? `cat-${key}` : "cat-custom";
}

function createRowElement(item) {
  const status = item.status || "pending";
  const statusText = statusLabel(status);
  const sentence = resultSentence(item);
  const sourceUrl = item.source_url || "";
  const safeDetailUrl = safeHttpUrl(item.detail_url);
  const hash = String(item.hash || "");
  const name = String(item.name || "");

  return el(
    "tr",
    { id: `row-${hash}`, class: selected.has(hash) ? "selected" : "" },
    el(
      "td",
      null,
      el("input", {
        class: "checkbox row-checkbox",
        type: "checkbox",
        checked: selected.has(hash),
        dataset: { rowHash: hash },
        "aria-label": `选择 ${name}`,
      })
    ),
    el(
      "td",
      { class: "name-cell" },
      el("div", { class: "item-name", title: name, text: name }),
      el("div", { class: "item-meta", text: `${hash.slice(0, 16)}…` })
    ),
    el(
      "td",
      null,
      el("span", {
        class: `chip ${safeCategoryClass(item.category)}`,
        text: item.category || "待分类",
      })
    ),
    el("td", { class: "size-cell", text: item.size || "—" }),
    el(
      "td",
      { class: "result-cell", title: `${statusText} · ${sentence}` },
      el("span", {
        class: `badge badge-${statusTone(status)}`,
        text: statusText,
      }),
      el("span", { class: "result-text", text: sentence })
    ),
    el(
      "td",
      { class: "source-cell", title: sourceUrl || "来源未记录" },
      el(
        "div",
        { class: "source-line" },
        el("span", {
          class: `tag tag-${sourceKindClass(item.source_kind)}`,
          text: sourceKindLabel(item.source_kind),
        }),
        el("span", {
          class: "source-url",
          text: sourceUrl ? shortUrl(sourceUrl, 30) : "",
        }),
        safeDetailUrl &&
          el("a", {
            class: "detail-link",
            href: safeDetailUrl,
            target: "_blank",
            rel: "noopener noreferrer",
            title: "打开磁力所在详情页",
            text: "详情",
          })
      )
    )
  );
}

/* O(1) 单行就地修补：WS 进度/状态增量不再重建 200 行 DOM。 */
function patchRow(item) {
  if (!item || !item.hash || !itemState.matches(item)) return false;
  const tr = $(`row-${item.hash}`);
  if (!tr) return false;
  const status = item.status || "pending";
  const statusText = statusLabel(status);
  const sentence = resultSentence(item);
  const chip = tr.querySelector(".chip");
  if (chip) {
    chip.className = `chip ${safeCategoryClass(item.category)}`;
    chip.textContent = item.category || "待分类";
  }
  const resultCell = tr.querySelector(".result-cell");
  if (resultCell) resultCell.title = `${statusText} · ${sentence}`;
  const badge = tr.querySelector(".badge");
  if (badge) {
    badge.className = `badge badge-${statusTone(status)}`;
    badge.textContent = statusText;
  }
  const textEl = tr.querySelector(".result-text");
  if (textEl) textEl.textContent = sentence;
  const counts = activeCounts();
  renderFilterIndicator(counts);
  updateCounts(null, counts);
  return true;
}

function renderTable() {
  if (renderTableRafId !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(renderTableRafId);
    renderTableRafId = null;
  }
  const rows = visibleItems();
  const effectiveTotal =
    serverPaged && Number.isFinite(serverTotal) ? serverTotal : rows.length;
  if (!serverPaged) {
    const pages = pageCountOf(rows.length);
    if (currentPage > pages) currentPage = pages;
  }
  const pageRows = currentPageRows(rows);
  const tbody = $("tbody");
  const frag = document.createDocumentFragment();
  for (const item of pageRows) frag.appendChild(createRowElement(item));
  tbody.replaceChildren(frag);
  $("emptyState").style.display = pageRows.length ? "none" : "grid";
  const counts = activeCounts();
  const statusNote =
    itemState.statusFilter !== "all"
      ? `「${STATUS_FILTER_LABELS[itemState.statusFilter] || itemState.statusFilter}」状态下`
      : "";
  $("emptyTitle").textContent = counts.all ? "没有匹配结果" : "资源库为空";
  $("emptyCopy").textContent = counts.all
    ? `没有${statusNote}符合条件的资源；调整搜索词、分类或状态筛选后重试。`
    : "在 Mac 上复制磁力或网址，或从左侧提交网址采集。";
  renderFilterIndicator(counts);
  renderPagination(effectiveTotal);
  updateCounts(pageRows, counts);
}

function renderFilterIndicator(counts = activeCounts()) {
  const chip = $("statusFilterChip");
  if (!chip) return;
  const bucket = itemState.statusFilter;
  if (bucket === "all") {
    chip.hidden = true;
    chip.textContent = "";
    return;
  }
  chip.hidden = false;
  chip.textContent = `仅看：${STATUS_FILTER_LABELS[bucket] || bucket}（${counts[bucket] || 0}）`;
  chip.title = "点这里恢复显示全部状态";
}

function pruneSelectionForFilterChange() {
  if (!selected.size) return;
  if (serverPaged || serverFiltered) {
    selected.clear();
    return;
  }
  for (const hash of [...selected]) {
    const it = items.get(hash);
    if (!it || !itemState.matches(it)) selected.delete(hash);
  }
}

function setStatusFilter(bucket) {
  const nextBucket = bucket || "all";
  const changed = itemState.statusFilter !== nextBucket;
  itemState.setStatusFilter(nextBucket);
  if (changed) pruneSelectionForFilterChange();
  resetPage();
  document.querySelectorAll(".stat[data-status]").forEach((card) => {
    card.setAttribute(
      "aria-pressed",
      card.dataset.status === nextBucket ? "true" : "false"
    );
  });
  renderTable();
  if (serverPaged || serverFiltered) loadItems({ cursor: null });
}

function setFilter(category) {
  const nextCategory = category || "all";
  const changed = itemState.category !== nextCategory;
  itemState.setFilter(nextCategory);
  if (changed) pruneSelectionForFilterChange();
  resetPage();
  document
    .querySelectorAll(".filter-tab")
    .forEach((tab) =>
      tab.classList.toggle("active", tab.dataset.cat === nextCategory)
    );
  renderTable();
  if (serverPaged || serverFiltered) loadItems({ cursor: null });
}

async function loadCategories() {
  try {
    const data = await apiClient.fetch("/api/categories", {
      reportNetworkError: false,
    });
    if (!Array.isArray(data?.categories)) return;
    const nav = $("filterTabs");
    if (!nav) return;
    const serverCats = new Set();
    for (const cat of data.categories) {
      const name = String(cat || "").trim();
      if (name) serverCats.add(name);
    }
    const existing = new Set();
    for (const node of [...nav.querySelectorAll(".filter-tab[data-cat]")]) {
      const cat = node.dataset.cat;
      if (!STATIC_FILTER_CATEGORIES.has(cat) && !serverCats.has(cat)) {
        node.remove();
        continue;
      }
      existing.add(cat);
    }
    const frag = document.createDocumentFragment();
    for (const name of serverCats) {
      if (existing.has(name)) continue;
      existing.add(name);
      frag.appendChild(
        el("button", {
          class: `filter-tab${itemState.category === name ? " active" : ""}`,
          type: "button",
          dataset: { cat: name, action: "cat-filter" },
          text: name,
        })
      );
    }
    if (frag.childNodes.length > 0) nav.appendChild(frag);
    if (
      itemState.category !== "all" &&
      !STATIC_FILTER_CATEGORIES.has(itemState.category) &&
      !serverCats.has(itemState.category)
    ) {
      setFilter("all");
    }
  } catch {
    /* 动态分类拉取失败时保留内置 10 项 */
  }
}

/* O(1) 行选中：直接切换目标行样式与计数，不重建整张表。 */
function toggleRow(hash, checked) {
  itemState.select(hash, checked);
  const tr = $(`row-${hash}`);
  if (tr) {
    tr.classList.toggle("selected", checked);
    const cb = tr.querySelector(".row-checkbox");
    if (cb) cb.checked = checked;
  }
  updateCounts();
}

function syncVisibleSelectionDOM() {
  const tbody = $("tbody");
  if (tbody) {
    for (const tr of tbody.children) {
      const cb = tr.querySelector(".row-checkbox");
      if (!cb) continue;
      const isSelected = selected.has(cb.dataset.rowHash);
      tr.classList.toggle("selected", isSelected);
      cb.checked = isSelected;
    }
  }
  updateCounts();
}

function updateSelectionUI() {
  syncVisibleSelectionDOM();
}

function toggleVisible(checked) {
  for (const item of currentPageRows()) {
    itemState.select(item.hash, checked);
  }
  updateSelectionUI();
}

function selectAllVisible() {
  toggleVisible(true);
}

function selectNone() {
  itemState.clearSelection();
  updateSelectionUI();
}

function updateCounts(precomputedRows = null, precomputedCounts = null) {
  const counts = precomputedCounts || activeCounts();
  const map = {
    totalCount: counts.all,
    activeCount: counts.active,
    pausedCount: counts.paused,
    successCount: counts.done,
    errorCount: counts.failed,
    selCount: selected.size,
  };
  for (const [id, val] of Object.entries(map)) {
    const node = $(id);
    if (node) node.textContent = String(val);
  }
  const readonly = authMode() === "readonly";
  $("dlBtn").disabled =
    readonly ||
    selected.size === 0 ||
    writeActionsInFlight.has("download-selected");
  const clearButton = $("clearBtn");
  if (clearButton) {
    clearButton.title = counts.all
      ? `清空资源库（${counts.all} 条，需要二次确认）`
      : "资源库已经是空的";
  }
  let pageLen = 0;
  let selectedVisible = 0;
  const rowsForCheck =
    precomputedRows || (renderTableRafId !== null ? currentPageRows() : null);
  if (rowsForCheck) {
    pageLen = rowsForCheck.length;
    for (const item of rowsForCheck) {
      if (selected.has(item.hash)) selectedVisible += 1;
    }
  } else {
    const tbody = $("tbody");
    if (tbody) {
      for (const tr of tbody.children) {
        const cb = tr.querySelector(".row-checkbox");
        if (!cb) continue;
        pageLen += 1;
        if (selected.has(cb.dataset.rowHash)) selectedVisible += 1;
      }
    }
  }
  const header = $("headerCheckbox");
  header.checked = pageLen > 0 && selectedVisible === pageLen;
  header.indeterminate = selectedVisible > 0 && selectedVisible < pageLen;
  $("workspaceSubtitle").textContent = counts.all
    ? `${counts.all} 个资源 · ${selected.size} 个已选${
        itemState.statusFilter === "all"
          ? ""
          : ` · 仅看${STATUS_FILTER_LABELS[itemState.statusFilter] || itemState.statusFilter}`
      }`
    : "等待新任务";
}

/* ---- 文本与时间格式化 ---- */
function midTruncate(value, limit = 34) {
  const text = String(value || "");
  if (!limit || text.length <= limit) return text;
  const head = Math.ceil((limit - 1) / 2);
  const tail = Math.floor((limit - 1) / 2);
  return `${text.slice(0, head)}…${text.slice(text.length - tail)}`;
}

function shortUrl(value, limit = 34) {
  if (!value) return "—";
  const raw = String(value);
  let text = "";
  try {
    const url = new URL(raw);
    if (url.hostname)
      text = `${url.hostname}${url.pathname === "/" ? "" : url.pathname}`;
  } catch {
    /* 磁力链接等按原文截断 */
  }
  return midTruncate(text || raw, limit);
}

function timeOf(value) {
  const time = MagnetTime.parse(value);
  return Number.isFinite(time) ? time : 0;
}

const formatRelative = (value) => MagnetTime.relative(value);
const formatClock = (value) => MagnetTime.clock(value);

function formatDuration(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 0) return "—";
  if (value < 1000) return `${Math.round(value)}ms`;
  const seconds = value / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)}s`;
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}m${String(whole % 60).padStart(2, "0")}s`;
}

/* ---- 活动日志与按钮/进度条状态 ---- */
const LOG_DEDUPE_WINDOW_MS = 8000;
const LOG_DEDUPE_MAX_ENTRIES = 500;
const logDedupe = new Map();

function pruneLogDedupe(now) {
  for (const [k, ts] of logDedupe) {
    if (now - ts >= LOG_DEDUPE_WINDOW_MS) logDedupe.delete(k);
  }
  while (logDedupe.size > LOG_DEDUPE_MAX_ENTRIES) {
    const oldest = logDedupe.keys().next().value;
    if (oldest === undefined) break;
    logDedupe.delete(oldest);
  }
}

function addLog(message, type = "") {
  const level = type === "warning" ? "warn" : type;
  const now = Date.now();
  const dedupeKey =
    level === "warn" &&
    message.startsWith("下载中心状态异常，请在下载中心中检查该任务")
      ? "qbit-transient-retry"
      : `${level}:${message}`;
  if (now - (logDedupe.get(dedupeKey) || 0) < LOG_DEDUPE_WINDOW_MS) return;
  logDedupe.set(dedupeKey, now);
  if (logDedupe.size > 200) pruneLogDedupe(now);
  const box = $("logBox");
  box.appendChild(
    el(
      "div",
      { class: "log-line" },
      el("span", {
        class: "log-time",
        text: new Date().toLocaleTimeString("zh-CN", { hour12: false }),
      }),
      el("span", { class: `log-msg ${level}`, text: message })
    )
  );
  box.scrollTop = box.scrollHeight;
  while (box.children.length > 150) box.firstElementChild.remove();
}

function clearLog() {
  $("logBox").replaceChildren();
}

function logDownloadState(item, msg) {
  const name = item.name || item.hash;
  if (msg.status === "queued") addLog(`已进入下载中心队列 · ${name}`, "info");
  else if (msg.status === "downloading") {
    addLog(`下载中 ${Math.round(msg.progress || 0)}% · ${name}`, "found");
  } else if (msg.status === "paused") {
    addLog(`已暂停（在下载中心里继续即可下载）· ${name}`, "info");
  } else if (msg.status === "success") addLog(`下载完成 · ${name}`, "found");
  else if (msg.status === "error") {
    if (msg.error_msg) addLog(`下载失败 · ${name} · ${msg.error_msg}`, "error");
    else addLog(`下载中心状态异常，请在下载中心中检查该任务 · ${name}`, "warn");
  }
}

function setButtonBusy(button, busy, label = "") {
  if (!button) return;
  const span = button.querySelector?.("span") || null;
  if (!button.dataset.label) {
    button.dataset.label = span ? span.textContent : button.textContent || "";
  }
  button.disabled = Boolean(busy);
  button.dataset.busy = busy ? "true" : "false";
  button.setAttribute("aria-busy", busy ? "true" : "false");
  button.classList.toggle("loading", Boolean(busy));
  const icon =
    button.querySelector?.("i[data-lucide], .icon-glyph, svg") || null;
  if (icon && icon.dataset) {
    if (busy) {
      if (!button.dataset.origIcon && icon.dataset.lucide) {
        button.dataset.origIcon = icon.dataset.lucide;
      }
      icon.dataset.lucide = "loader-circle";
      icon.textContent = ICON_SYMBOLS["loader-circle"];
    } else if (button.dataset.origIcon) {
      icon.dataset.lucide = button.dataset.origIcon;
      icon.textContent = ICON_SYMBOLS[button.dataset.origIcon] || "•";
    }
  }
  const textTarget = span || button;
  textTarget.textContent = busy
    ? label || button.dataset.label
    : button.dataset.label;
}

const setCrawling = (active) => {
  setButtonBusy($("crawlBtn"), active, "提交中");
  applyAuthControls();
};

function setProgress(percent) {
  if (progressResetTimer !== null) {
    clearTimeout(progressResetTimer);
    progressResetTimer = null;
  }
  $("progressBar").style.width = `${percent}%`;
}

function scheduleProgressReset(delayMs = 900) {
  if (progressResetTimer !== null) clearTimeout(progressResetTimer);
  progressResetTimer = setTimeout(() => {
    progressResetTimer = null;
    $("progressBar").style.width = "0%";
  }, delayMs);
}

function syncCrawlProgress() {
  const jobs = [...ingest.jobs.values()];
  const runningJobs = jobs.filter(
    (job) => job.status === "queued" || job.status === "running"
  );
  if (runningJobs.length > 0) {
    runningJobs.forEach((job) => {
      if (job.job_id) ingest.activeJobIds.add(job.job_id);
    });
    if (!ingest.crawlActive) {
      ingest.crawlActive = true;
      setProgress(10);
    }
    return;
  }
  if (!ingest.crawlActive) {
    if (
      $("crawlBtn")?.dataset.busy === "true" &&
      !writeActionsInFlight.has("start-crawl")
    ) {
      setCrawling(false);
    }
    return;
  }
  ingest.crawlActive = false;
  if (!writeActionsInFlight.has("start-crawl")) setCrawling(false);
  const trackedIds = [...ingest.activeJobIds];
  ingest.activeJobIds.clear();
  const checkedJobs = trackedIds.length
    ? trackedIds.map((id) => ingest.jobs.get(id)).filter(Boolean)
    : latestJob()
      ? [latestJob()]
      : [];
  if (
    checkedJobs.some((job) => job.status === "failed" || job.status === "error")
  ) {
    setProgress(0);
    return;
  }
  setProgress(100);
  scheduleProgressReset(900);
}

/* ---- 运行状态轮询 ---- */
async function checkStatus({ force = false } = {}) {
  if (statusInFlight && !force) return statusInFlight;
  const seq = ++statusRequestSeq;
  const task = (async () => {
    let snapshot = null;
    try {
      snapshot = await apiClient.fetch("/api/v1/status?jobs=20");
    } catch (error) {
      if (seq === statusRequestSeq) handleStatusFailure(error);
      return;
    } finally {
      if (seq === statusRequestSeq) statusInFlight = null;
    }
    if (seq !== statusRequestSeq) return;
    lastAuthCode = "";
    statusSnapshotOk = true;
    renderAuthState();
    const qbit = snapshot?.qbit || {};
    setQbitState(
      qbit.ok ? "online" : "offline",
      qbit.ok ? "" : String(qbit.reason || ""),
      qbit.ok ? "" : String(qbit.hint || "")
    );
    applyStatusSnapshot(snapshot);
  })();
  statusInFlight = task;
  return task;
}

function setCrawlerState(text, state = "unknown") {
  const dot = $("crawlerDetailDot");
  const label = $("crawlerDetail");
  if (dot) {
    dot.className = `dot ${state === "online" ? "online" : state === "offline" ? "offline" : "idle"}`;
  }
  if (label) label.textContent = text;
}

function handleStatusFailure(error) {
  statusSnapshotOk = false;
  renderMacStatus();
  if (error && error.status === 401) {
    auth.write = false;
    auth.trusted = false;
    if (!auth.mode) auth.mode = "strict";
    renderAuthState();
    setQbitState("readonly", "只读 · 未授权查询");
    setCrawlerState("只读 · 未授权查询", "unknown");
    return;
  }
  const detail = error?.status
    ? `状态接口失败（${error.status}）`
    : "连不上 NAS";
  setQbitState("unknown", detail);
  setCrawlerState(`状态未知 · ${detail}`, "offline");
  reportError(error, {
    context: "读取运行状态失败",
    key: error?.status ? "status:failed" : "status:network",
  });
}

function setQbitState(state, detail = "", hint = "") {
  const online = state === "online";
  const readonly = state === "readonly";
  const text = online
    ? "下载中心在线"
    : state === "offline"
      ? "下载中心离线"
      : readonly
        ? "下载中心状态 · 需要授权"
        : "下载中心状态未知";
  const dotClass = `dot ${online ? "online" : readonly ? "idle" : "offline"}`;
  $("dotQbit").className = dotClass;
  const label = $("qbitStatus");
  const short =
    detail && detail.length > 42 ? `${detail.slice(0, 42)}…` : detail;
  label.textContent = short ? `${text} · ${short}` : text;
  label.title = detail || hint || text;
  const configDot = $("configDot");
  if (configDot) configDot.className = dotClass;
}

/* ---- 采集中心：任务面板 / 批次提示条 / Mac 上报 ---- */
const JOB_STATUS = {
  queued: { label: "等待", tone: "queued" },
  running: { label: "进行中", tone: "running" },
  done: { label: "完成", tone: "done" },
  error: { label: "失败", tone: "failed" },
  failed: { label: "失败", tone: "failed" },
};

const INGEST_STATUS = {
  accepted: { label: "已入库", tone: "done" },
  duplicate: { label: "重复", tone: "muted" },
  rejected: { label: "被拒", tone: "failed" },
};

const jobTone = (status) => (JOB_STATUS[status] || JOB_STATUS.queued).tone;
const jobLabel = (status) => (JOB_STATUS[status] || JOB_STATUS.queued).label;
const jobTime = (job) => timeOf(job && (job.created_at || job.updated_at));
const sortedJobs = () =>
  [...ingest.jobs.values()].sort((a, b) => jobTime(b) - jobTime(a));
const latestJob = () => sortedJobs()[0] || null;
const jobUrl = (job) => job?.url || "";

function batchSentence(job) {
  const summary = String(job?.summary || "").trim();
  const status = job?.status;
  if (summary)
    return status === "running" && !summary.includes("…")
      ? `${summary}…`
      : summary;
  const added = Number(job?.added || 0);
  if (status === "running")
    return added ? `正在找磁力 · 已收到 ${added} 条…` : "正在找磁力…";
  if (status === "queued") return "任务排队中";
  if (status === "error" || status === "failed") {
    return job?.reason_label ? `抓取失败：${job.reason_label}` : "抓取失败";
  }
  return added ? `已收到 ${added} 条` : "没有找到磁力";
}

function canRetryJob(job) {
  if (!job?.job_id) return false;
  return (
    job.status === "error" ||
    job.status === "failed" ||
    (job.status === "done" && !Number(job.added || 0))
  );
}

function renderBatchBar() {
  const bar = $("batchBar");
  const job = latestJob();
  if (!job || ingest.batchDismissed) {
    bar.hidden = true;
    return;
  }
  const status = job.status || "queued";
  bar.hidden = false;
  bar.dataset.status = status;
  $("batchDot").className = `batch-dot ${jobTone(status)}`;
  const text = $("batchText");
  text.textContent = batchSentence(job);
  text.title = job.summary || "";
  const meta = $("batchMeta");
  const url = jobUrl(job);
  meta.textContent = url ? shortUrl(url, 32) : "";
  meta.title = url;
  $("batchRetry").hidden = !canRetryJob(job);
}

function jobNote(job) {
  const errors = Array.isArray(job.errors) ? job.errors.length : 0;
  if (job.status === "error" || job.status === "failed") {
    return job.summary || job.message || "抓取失败";
  }
  if (job.status === "queued") return "排队中";
  if (job.status === "running") return errors ? `${errors} 处页面失败` : "";
  if (!Number(job.added || 0)) return job.summary || "没有找到磁力";
  if (errors) return `${errors} 处页面失败`;
  return Number(job.duplicates || 0) ? `${job.duplicates} 条库里已有` : "";
}

function createJobRowElement(job) {
  const status = job.status || "queued";
  const note = jobNote(job);
  const url = jobUrl(job);
  return el(
    "div",
    { class: "job-row", dataset: { status } },
    el("span", { class: "job-url", title: url, text: shortUrl(url, 36) }),
    el("span", {
      class: `badge badge-${jobTone(status)}`,
      text: jobLabel(status),
    }),
    el("span", {
      class: "job-counts",
      text: `入库 ${job.added || 0} · 找到 ${job.found || 0} · 重复 ${job.duplicates || 0}`,
    }),
    el("span", { class: "job-time", text: formatDuration(job.elapsed_ms) }),
    el("span", { class: "job-note", title: note, text: note }),
    el(
      "span",
      { class: "job-action" },
      canRetryJob(job) &&
        el("button", {
          class: "button tiny",
          type: "button",
          dataset: { retryJob: String(job.job_id || "") },
          text: "重试",
        })
    )
  );
}

function renderJobs() {
  if (renderJobsRafId !== null && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(renderJobsRafId);
    renderJobsRafId = null;
  }
  const jobs = sortedJobs();
  $("jobsCount").textContent = String(jobs.length);
  const active = jobs.filter(
    (job) => job.status === "queued" || job.status === "running"
  ).length;
  $("jobsSummary").textContent = jobs.length
    ? active
      ? `${active} 个进行中`
      : "最近任务都结束了"
    : "还没有抓取任务";
  const jobsBody = $("jobsBody");
  if (!jobs.length) {
    jobsBody.replaceChildren(
      el("div", { class: "jobs-empty", text: "还没有抓取任务" })
    );
    return;
  }
  const frag = document.createDocumentFragment();
  for (const job of jobs) frag.appendChild(createJobRowElement(job));
  jobsBody.replaceChildren(frag);
  applyAuthControls();
}

function scheduleJobsRender() {
  if (typeof requestAnimationFrame !== "function") {
    renderJobs();
    renderBatchBar();
    return;
  }
  if (renderJobsRafId !== null) return;
  renderJobsRafId = requestAnimationFrame(() => {
    renderJobsRafId = null;
    renderJobs();
    renderBatchBar();
  });
}

async function retryJob(jobId, button = null) {
  if (!jobId) return;
  await runWriteAction(
    `retry:${jobId}`,
    button,
    "重试中",
    async () => {
      try {
        const data = await apiClient.fetch(
          `/api/v1/jobs/${encodeURIComponent(jobId)}/retry`,
          { method: "POST" }
        );
        if (data && data.ok === false) {
          reportError(
            {
              message: `重试未被接受：${data.reason || "未知原因"}`,
              hint: "任务可能已经结束或在排队；刷新任务列表确认后再说。",
              code: "job_retry_rejected",
            },
            { context: "重新排队失败", key: `job:retry:${jobId}` }
          );
          return;
        }
        const job = ingest.jobs.get(jobId) || {};
        addLog(`任务已重新排队 · ${shortUrl(job.url)}`, "info");
        toast("任务已重新排队", "success", { key: `job:retried:${jobId}` });
        checkStatus();
      } catch (error) {
        reportError(error, {
          context: "重新排队失败",
          key: `job:retry:${jobId}`,
        });
      }
    },
    { actionLabel: "重试任务" }
  );
}

function retryLatestJob() {
  const job = latestJob();
  if (job) retryJob(job.job_id, $("batchRetry"));
}

function dismissBatch() {
  ingest.batchDismissed = true;
  renderBatchBar();
}

function setJobsOpen(open) {
  const panel = $("jobsPanel");
  panel.dataset.open = open ? "true" : "false";
  panel
    .querySelector(".jobs-head")
    ?.setAttribute("aria-expanded", open ? "true" : "false");
}

const toggleJobsPanel = () =>
  setJobsOpen($("jobsPanel").dataset.open !== "true");

function openJobsPanel() {
  setJobsOpen(true);
  renderJobs();
  const panel = $("jobsPanel");
  panel.scrollIntoView?.({ block: "nearest", behavior: "smooth" });
  panel.classList.add("flash");
  setTimeout(() => panel.classList.remove("flash"), 900);
}

/* ---- Mac 上报状态灯 ---- */
const ingestStatusMeta = (status) =>
  INGEST_STATUS[status] || { label: status || "未知", tone: "muted" };

const INGEST_KIND_LABELS = { magnet: "磁力", url: "网址", torrent_url: "种子" };
const ingestKindLabel = (kind) => INGEST_KIND_LABELS[kind] || "上报";

function createMacEventElement(event) {
  const meta = ingestStatusMeta(event.status);
  const reason = event.reason || event.device || "";
  return el(
    "div",
    { class: "mac-event" },
    el("span", { class: "mac-kind", text: ingestKindLabel(event.kind) }),
    el("span", { class: `badge badge-${meta.tone}`, text: meta.label }),
    el("span", { class: "mac-reason", title: reason, text: reason }),
    el("span", {
      class: "mac-time",
      title: formatClock(event.created_at),
      text: formatRelative(event.created_at) || "刚刚",
    })
  );
}

function renderMacStatus() {
  const chip = $("macChip");
  const label = $("macLabel");
  const dot = $("dotMac");
  const sub = $("macPanelSub");
  const relative = formatRelative(ingest.lastEventAt);
  if (relative) {
    const stale = Date.now() - timeOf(ingest.lastEventAt) > 30 * 60 * 1000;
    dot.className = `dot ${stale ? "idle" : "online"}`;
    label.textContent = `Mac · ${relative}`;
    chip.title = `Mac 最近一次上报：${relative}（${formatClock(ingest.lastEventAt)}）`;
    sub.textContent = relative;
  } else if (statusSnapshotOk === false) {
    dot.className = "dot idle";
    label.textContent = "Mac 上报 · 未知";
    chip.title = "暂时读不到上报记录（状态接口失败），不能据此判断有没有上报";
    sub.textContent = "暂时读不到上报记录";
  } else {
    dot.className = "dot idle";
    label.textContent = "Mac 上报";
    chip.title = statusSnapshotOk ? "还没有收到 Mac 上报" : "正在确认上报记录";
    sub.textContent = statusSnapshotOk ? "还没有收到上报" : "等待上报";
  }
  const events = ingest.events.slice(0, 5);
  const macEventsEl = $("macEvents");
  if (!events.length) {
    macEventsEl.replaceChildren(
      el("div", {
        class: "mac-empty",
        text: "还没有收到上报。在 Mac 上复制磁力或网址即可。",
      })
    );
    return;
  }
  const frag = document.createDocumentFragment();
  for (const ev of events) frag.appendChild(createMacEventElement(ev));
  macEventsEl.replaceChildren(frag);
}

function toggleMacPanel() {
  const panel = $("macPanel");
  const open = panel.hidden;
  panel.hidden = !open;
  $("macChip").setAttribute("aria-expanded", open ? "true" : "false");
}

function closeMacPanel() {
  const panel = $("macPanel");
  if (panel.hidden) return;
  panel.hidden = true;
  $("macChip").setAttribute("aria-expanded", "false");
}

/* ---- 任务 / 上报事件合流 ---- */
const TERMINAL_JOB_STATUSES = new Set(["done", "error", "failed"]);
const NON_TERMINAL_JOB_STATUSES = new Set(["queued", "running"]);

function jobAttemptsOf(job) {
  const num = Number(job?.attempts);
  return Number.isFinite(num) && num >= 0 ? num : null;
}

function jobUpdatedTs(job) {
  if (!job) return 0;
  return timeOf(job.updated_at || job.finished_at || job.created_at);
}

function mergeJob(job) {
  if (!job?.job_id) return false;
  const prev = ingest.jobs.get(job.job_id);
  if (!prev) {
    ingest.jobs.set(job.job_id, job);
    return true;
  }
  const prevAttempts = jobAttemptsOf(prev);
  const nextAttempts = jobAttemptsOf(job);
  if (prevAttempts !== null && nextAttempts !== null) {
    if (nextAttempts < prevAttempts) return false;
    if (nextAttempts > prevAttempts) {
      ingest.jobs.set(job.job_id, job);
      return true;
    }
  }
  const prevTs = jobUpdatedTs(prev);
  const nextTs = jobUpdatedTs(job);
  if (prevTs > 0 && nextTs > 0 && nextTs < prevTs) {
    return false;
  }
  if (
    TERMINAL_JOB_STATUSES.has(prev.status) &&
    NON_TERMINAL_JOB_STATUSES.has(job.status) &&
    !(prevTs > 0 && nextTs > prevTs)
  ) {
    return false;
  }
  ingest.jobs.set(job.job_id, job);
  return true;
}

function applyJobUpdate(job) {
  if (!job?.job_id) return;
  const isNew = !ingest.jobs.has(job.job_id);
  if (!mergeJob(job)) return;
  trimJobs();
  if (job.job_id !== ingest.batchJobId) {
    ingest.batchJobId = job.job_id;
    ingest.batchDismissed = false;
  }
  if (isNew) fieldPulse(0.5);
  scheduleJobsRender();
  const isTerminalError = job.status === "error" || job.status === "failed";
  if (job.status === "done" || isTerminalError) {
    addLog(
      `${jobLabel(job.status)} · ${job.summary || shortUrl(job.url)}`,
      isTerminalError ? "error" : "found"
    );
    scheduleItemsRefresh(400);
  }
  syncCrawlProgress();
}

function receiveIngestEvent(msg) {
  const event = {
    event_id: msg.event_id || `ws-${Date.now()}`,
    kind: msg.kind || "",
    status: msg.status || "",
    reason: msg.reason || "",
    device: msg.device || "",
    item_id: msg.item_id || "",
    job_id: msg.job_id || "",
    created_at: msg.created_at || new Date().toISOString(),
  };
  ingest.events = [
    event,
    ...ingest.events.filter((item) => item.event_id !== event.event_id),
  ].slice(0, 12);
  if (
    !ingest.lastEventAt ||
    timeOf(event.created_at) >= timeOf(ingest.lastEventAt)
  ) {
    ingest.lastEventAt = event.created_at;
  }
  fieldPulse(0.35);
  renderMacStatus();
  addLog(
    `Mac 上报 · ${ingestKindLabel(event.kind)} · ${ingestStatusMeta(event.status).label}`,
    event.status === "rejected" ? "warn" : "info"
  );
  if (event.status === "accepted") scheduleItemsRefresh(300);
}

function trimJobs(limit = 30) {
  if (ingest.jobs.size <= limit) return;
  sortedJobs()
    .slice(limit)
    .forEach((job) => ingest.jobs.delete(job.job_id));
}

function applyStatusSnapshot(data) {
  if (!data || typeof data !== "object") return;
  for (const job of Array.isArray(data.jobs) ? data.jobs : []) {
    mergeJob(job);
  }
  trimJobs();
  const newest = latestJob();
  if (newest && newest.job_id !== ingest.batchJobId) {
    ingest.batchJobId = newest.job_id;
    ingest.batchDismissed = false;
  }
  if (Array.isArray(data.recent_events)) {
    const merged = new Map();
    for (const ev of ingest.events)
      if (ev?.event_id) merged.set(ev.event_id, ev);
    for (const ev of data.recent_events) {
      if (!ev?.event_id) continue;
      const prev = merged.get(ev.event_id) || {};
      merged.set(ev.event_id, {
        ...prev,
        ...ev,
        created_at: ev.created_at || prev.created_at || "",
      });
    }
    ingest.events = [...merged.values()]
      .sort((a, b) => timeOf(b.created_at) - timeOf(a.created_at))
      .slice(0, 12);
  }
  const lastEventAt = data.last_event_at || ingest.events[0]?.created_at || "";
  if (lastEventAt) ingest.lastEventAt = lastEventAt;
  if (data.crawler && typeof data.crawler === "object") {
    const ok = Boolean(data.crawler.ok);
    setCrawlerState(
      ok ? "可用 · 边抓边入库" : "不可用",
      ok ? "online" : "offline"
    );
  }
  renderJobs();
  renderBatchBar();
  renderMacStatus();
  syncCrawlProgress();
  if (!itemsLoadedOnce && Number(data.items_total) > 0 && !itemsLoading) {
    scheduleItemsRefresh(0);
  }
}

/* ---- 资源列表分页刷新 ---- */
function cancelItemsRefresh() {
  clearTimeout(itemsRefreshTimer);
  itemsRefreshTimer = null;
  itemsRefreshDeadline = 0;
  deferredItemsRefreshDelay = null;
}

function scheduleItemsRefresh(
  delay = 300,
  maxWait = ITEMS_REFRESH_MAX_WAIT_MS
) {
  if (pageNavInFlight) {
    deferredItemsRefreshDelay =
      deferredItemsRefreshDelay === null
        ? delay
        : Math.min(deferredItemsRefreshDelay, delay);
    return;
  }
  const now = Date.now();
  if (!itemsRefreshDeadline) {
    itemsRefreshDeadline = now + Math.max(0, maxWait);
  }
  const remaining = itemsRefreshDeadline - now;
  const effectiveDelay = Math.max(0, Math.min(delay, remaining));
  clearTimeout(itemsRefreshTimer);
  itemsRefreshTimer = setTimeout(() => {
    itemsRefreshTimer = null;
    itemsRefreshDeadline = 0;
    if (pageNavInFlight) {
      deferredItemsRefreshDelay = 0;
      return;
    }
    loadItems();
  }, effectiveDelay);
}

async function loadItems({
  cursor = undefined,
  targetPage = undefined,
  targetStack = undefined,
} = {}) {
  cancelItemsRefresh();
  clearTimeout(searchFetchTimer);
  const seq = ++itemsRequestSeq;
  const inFlightAdded = new Set();
  inFlightWsAddedBySeq.set(seq, inFlightAdded);
  const pendingPage = targetPage !== undefined ? targetPage : currentPage;
  const activeCursor =
    cursor !== undefined ? cursor : (cursorStack[pendingPage - 1] ?? null);
  const isFiltered = hasActiveFilter();
  const params = new URLSearchParams({
    order: "newest",
    limit: String(PAGE_SIZE),
  });
  if (itemState.category && itemState.category !== "all")
    params.set("category", itemState.category);
  if (itemState.statusFilter && itemState.statusFilter !== "all") {
    params.set("status_bucket", itemState.statusFilter);
  }
  if (itemState.query) params.set("q", itemState.query);
  if (activeCursor) params.set("cursor", activeCursor);
  itemsLoading = true;
  renderPagination(
    serverPaged && Number.isFinite(serverTotal)
      ? serverTotal
      : visibleItems().length
  );
  try {
    const data = await apiClient.fetch(`/api/items?${params.toString()}`, {
      reportNetworkError: false,
    });
    if (seq !== itemsRequestSeq) return "superseded";
    const list = Array.isArray(data?.items) ? data.items : null;
    if (!list) {
      itemsSyncPending = true;
      return "error";
    }
    const total = Number.isFinite(Number(data.total))
      ? Number(data.total)
      : list.length;
    if (list.length === 0 && pendingPage > 1) {
      resetPage();
      if (total > 0) {
        itemsLoading = false;
        return loadItems({ cursor: null });
      }
    } else if (targetPage !== undefined) {
      currentPage = pendingPage;
      if (targetStack) cursorStack = targetStack.slice();
    }
    const countsObj =
      data.counts && typeof data.counts === "object" ? data.counts : null;
    const unfilteredTotal =
      countsObj && Number.isFinite(Number(countsObj.all))
        ? Number(countsObj.all)
        : null;
    const wasServerPaged = serverPaged;
    nextCursor = typeof data.next_cursor === "string" ? data.next_cursor : null;
    serverTotal = total;
    serverCounts = countsObj;
    serverFiltered = isFiltered;
    serverPaged =
      Boolean(nextCursor) ||
      total > list.length ||
      currentPage > 1 ||
      (unfilteredTotal !== null && unfilteredTotal > PAGE_SIZE) ||
      (isFiltered && serverPaged);
    if (
      !wasServerPaged &&
      serverPaged &&
      currentPage > 1 &&
      activeCursor === null
    ) {
      resetPage();
    }
    const preserveHashes =
      !serverPaged && !serverFiltered && inFlightAdded.size > 0
        ? inFlightAdded
        : null;
    itemState.setPage(list, { preserveHashes });
    if ((serverPaged || serverFiltered) && inFlightAdded.size > 0) {
      const snapshotHashes = new Set(list.map((it) => it && it.hash));
      const missedInFlight = [...inFlightAdded].some(
        (h) => !snapshotHashes.has(h)
      );
      if (missedInFlight) scheduleItemsRefresh(300);
    }
    if (total === 0 && !isFiltered && itemState.items.size === 0) {
      selected.clear();
    } else if (!serverPaged && !serverFiltered) {
      for (const hash of [...selected]) {
        if (!itemState.items.has(hash)) selected.delete(hash);
      }
    }
    itemsLoadedOnce = true;
    itemsSyncPending = false;
    return "ok";
  } catch (error) {
    if (seq !== itemsRequestSeq) return "superseded";
    if (error && error.status === 401) return "error";
    if (error && error.status === 422 && activeCursor) {
      resetPage();
      itemsLoading = false;
      return loadItems({ cursor: null });
    }
    itemsSyncPending = true;
    addLog(
      `资源库刷新失败：${error.message}${error.hint ? `（${error.hint}）` : ""}`,
      "error"
    );
    return "error";
  } finally {
    inFlightWsAddedBySeq.delete(seq);
    if (seq === itemsRequestSeq) {
      itemsLoading = false;
      renderTable();
    }
  }
}

function refreshRelativeLabels() {
  renderBatchBar();
  renderMacStatus();
}

function setMobileView(view) {
  $("appWindow").dataset.mobileView = view;
  document
    .querySelectorAll(".mobile-nav button")
    .forEach((button) =>
      button.classList.toggle("active", button.dataset.view === view)
    );
}

/* ---- Toast 与统一错误上报 ---- */
const TOAST_TTL_MS = 5200;
const TOAST_DEDUPE_MS = 6000;
const TOAST_MAX_VISIBLE = 3;
const toastLive = new Map();

function removeToast(key) {
  const live = toastLive.get(key);
  if (!live) return;
  clearTimeout(live.timer);
  live.node.remove();
  toastLive.delete(key);
}

function trimToasts() {
  const stack = $("toastStack");
  while (stack.children.length > TOAST_MAX_VISIBLE) {
    const oldest = stack.firstElementChild;
    const key = oldest.dataset.toastKey;
    if (key) removeToast(key);
    else oldest.remove();
  }
}

function toast(message, type = "", { key = "", hint = "" } = {}) {
  const stack = $("toastStack");
  const dedupeKey = key ? `${type}:${key}` : `${type}:${message}`;
  const now = Date.now();
  const live = toastLive.get(dedupeKey);
  if (live && now - live.at < TOAST_DEDUPE_MS) {
    live.count += 1;
    live.at = now;
    const counter = live.node.querySelector(".toast-count");
    if (counter) {
      counter.textContent = `×${live.count}`;
      counter.hidden = false;
    }
    clearTimeout(live.timer);
    live.timer = setTimeout(() => removeToast(dedupeKey), TOAST_TTL_MS);
    return live.node;
  }
  const node = el(
    "div",
    {
      class: `toast ${type}`,
      dataset: { toastKey: dedupeKey },
      role: type === "error" ? "alert" : "status",
    },
    el("i", {
      dataset: {
        lucide:
          type === "error"
            ? "circle-alert"
            : type === "success"
              ? "circle-check"
              : "info",
      },
    }),
    el(
      "div",
      { class: "toast-body" },
      el("span", { class: "toast-text", text: message }),
      el("span", { class: "toast-count", hidden: true }),
      hint && el("span", { class: "toast-hint", text: hint })
    )
  );
  stack.appendChild(node);
  initIcons(node);
  trimToasts();
  const entry = {
    node,
    count: 1,
    at: now,
    timer: setTimeout(() => removeToast(dedupeKey), TOAST_TTL_MS),
  };
  toastLive.set(dedupeKey, entry);
  return node;
}

function reportError(error, { context = "", key = "" } = {}) {
  const detail = error?.message || String(error || "未知错误");
  const hint = error?.hint || "";
  addLog(`${context ? `${context}：` : ""}${detail}`, "error");
  const toastKey = key || `err:${error?.code || ""}:${detail}`;
  if (error && error.status === 401) {
    notifyAuthBlocked(context);
    return toastKey;
  }
  toast(context || "操作失败", "error", {
    key: toastKey,
    hint: hint || detail,
  });
  return toastKey;
}

function handleNetworkFailure(error) {
  addLog(`连不上 NAS：${error?.message || "网络不可达"}`, "error");
  setQbitState("unknown", "连不上 NAS");
}

/* ---- 授权状态机 ---- */
const AUTH_COPY = {
  trusted: {
    text: "局域网内可直接读写 · 浏览器不保存任何密钥",
    cls: "ok",
    hint: "",
  },
  readonly: {
    text: "这台设备当前只读 · NAS 要求 API Key",
    cls: "muted",
    hint: "只读浏览不受影响；下载、保存配置、清空这些写操作不会发送。API Key 只给 Mac 代理等程序使用，页面上不需要填写。",
  },
  unknown: {
    text: "无法确认访问状态（服务端没有回答 /api/auth）",
    cls: "muted",
    hint: "只读信息照常显示；写操作会先尝试，失败时说明原因。",
  },
  checking: { text: "正在确认访问状态…", cls: "muted", hint: "" },
};

const AUTH_REASON_COPY = {
  untrusted_host: {
    text: "访问地址受限 · 当前 Host 不在允许列表",
    cls: "muted",
    hint: "服务端拒绝了当前 Host 头（untrusted_host）。若通过域名或反向代理访问，请在 NAS 服务端将域名加入 TRUSTED_HOSTS 并检查 TRUSTED_PROXY_IPS / Host 转发配置。",
    buttonTitle: "当前访问地址（Host）不在服务端允许列表",
  },
  cross_origin: {
    text: "跨源访问受限 · 写操作与实时推送已拦截",
    cls: "muted",
    hint: "服务端检测到跨源请求（cross_origin）。请直接使用与服务同源的地址访问，或检查反代转发的 Origin / X-Forwarded-Proto 与 CORS_ALLOWED_ORIGINS 配置。",
    buttonTitle: "跨源请求已被服务端拦截（Origin 不匹配）",
  },
};

function authMode() {
  if (auth.write === true) return "trusted";
  if (auth.write === false) return "readonly";
  return auth.probe === "failed" ? "unknown" : "checking";
}

function getAuthCopy(mode = authMode()) {
  if (mode === "readonly" && AUTH_REASON_COPY[auth.reason]) {
    return AUTH_REASON_COPY[auth.reason];
  }
  return AUTH_COPY[mode] || AUTH_COPY.checking;
}

function canWriteNow() {
  const mode = authMode();
  return mode === "trusted" || mode === "unknown";
}

function applyAuthControls() {
  const readonly = authMode() === "readonly";
  const readonlyTitle =
    AUTH_REASON_COPY[auth.reason]?.buttonTitle ||
    "这台设备当前只读：NAS 要求 API Key";
  const applyButton = (btn, inFlightKey, extraDisabled = false) => {
    if (!btn) return;
    if (btn.dataset.origTitle === undefined)
      btn.dataset.origTitle = btn.title || "";
    btn.disabled =
      readonly ||
      extraDisabled ||
      btn.dataset.busy === "true" ||
      (inFlightKey ? writeActionsInFlight.has(inFlightKey) : false);
    btn.title = readonly ? readonlyTitle : btn.dataset.origTitle;
  };
  for (const [id, key] of [
    ["saveConfigBtn", "save-config"],
    ["crawlBtn", "start-crawl"],
    ["torrentBtn", "import-torrent"],
    ["classifyBtn", "reclassify-selected"],
  ]) {
    applyButton($(id), key);
  }
  applyButton($("clearBtn"), "clear-all", clearBusy);
  const latest = latestJob();
  applyButton($("batchRetry"), latest?.job_id ? `retry:${latest.job_id}` : "");
  document.querySelectorAll("[data-retry-job]").forEach((btn) => {
    applyButton(
      btn,
      btn.dataset.retryJob ? `retry:${btn.dataset.retryJob}` : ""
    );
  });
  applyButton($("dlBtn"), "download-selected", selected.size === 0);
  trackerController?.syncControls();
}

function renderAuthState() {
  const state = $("authState");
  if (!state) return;
  const mode = authMode();
  const copy = getAuthCopy(mode);
  state.textContent = copy.text;
  state.className = `auth-state ${copy.cls}`;
  const hint = $("authHint");
  if (hint) {
    hint.textContent = copy.hint || "";
    hint.hidden = !copy.hint;
  }
  document.body.dataset.authMode = mode;
  applyAuthControls();
}

function setRealtimeReadOnly() {
  const isUntrustedHost = auth.reason === "untrusted_host";
  const isCrossOrigin = auth.reason === "cross_origin";
  const label = isUntrustedHost
    ? "Host 受阻 · 实时事件未连接"
    : isCrossOrigin
      ? "跨源拒绝 · 实时事件未连接"
      : "只读 · 实时事件未连接";
  const detail = isUntrustedHost
    ? "当前访问 Host 不在服务端允许列表，请检查 TRUSTED_HOSTS / TRUSTED_PROXY_IPS 配置"
    : isCrossOrigin
      ? "服务端检测到跨源请求，请检查浏览器访问地址与反代 Origin / CORS_ALLOWED_ORIGINS 配置"
      : "写操作与实时推送需要授权；只读数据每 30 秒自动刷新";
  $("dotWs").className = "dot idle";
  $("wsDetailDot").className = "dot idle";
  $("wsStatus").textContent = label;
  $("wsDetail").textContent = detail;
  const chip = $("wsChip");
  if (chip) chip.title = `${label}：${detail}`;
}

function syncRealtimeChannel() {
  const mode = authMode();
  if (mode === "trusted" || mode === "unknown" || mode === "checking") {
    if (wsReconnectHalted || Date.now() < wsRateLimitedUntil) return;
    if (!ws) connectWS();
    return;
  }
  wsRateLimitedUntil = 0;
  wsReconnectHalted = false;
  clearWsRateLimitTimer();
  teardownWsTimers();
  if (ws) {
    const old = ws;
    ws = null;
    wsAuthed = false;
    try {
      old.close(4001, "readonly");
    } catch {
      /* 已断开 */
    }
  }
  setRealtimeReadOnly();
}

async function loadAuthState() {
  const seq = ++authProbeSeq;
  try {
    const data = await apiClient.fetch("/api/auth");
    if (seq !== authProbeSeq) return authMode();
    const legacyWritable = data && data.required === false;
    auth.mode =
      typeof data.mode === "string"
        ? data.mode
        : legacyWritable
          ? "trusted"
          : "strict";
    auth.write = typeof data.write === "boolean" ? data.write : legacyWritable;
    auth.trusted =
      typeof data.trusted === "boolean" ? data.trusted : auth.write === true;
    auth.keyState = typeof data.key === "string" ? data.key : "unknown";
    auth.reason = typeof data.reason === "string" ? data.reason : "";
    auth.probe = "ok";
  } catch {
    if (seq !== authProbeSeq) return authMode();
    auth.probe = "failed";
    auth.write = null;
    auth.reason = "";
  }
  renderAuthState();
  syncRealtimeChannel();
  return authMode();
}

function notifyAuthBlocked(actionLabel = "") {
  const code =
    auth.reason === "untrusted_host" || auth.reason === "cross_origin"
      ? auth.reason
      : "readonly";
  if (lastAuthCode === code) return;
  lastAuthCode = code;
  const reasonCopy = AUTH_REASON_COPY[auth.reason];
  const title = reasonCopy
    ? `${reasonCopy.text}：这个操作没有执行`
    : "只读模式：这个操作没有执行";
  const hint =
    reasonCopy?.hint ||
    "这台设备没有写权限（NAS 要求 API Key）。只读浏览不受影响；要写操作请在局域网内直接打开 NAS 页面。";
  addLog(
    `${actionLabel ? `${actionLabel}没有执行：` : ""}${title}。${hint}`,
    "warn"
  );
  toast(title, "info", { key: `auth:${code}`, hint });
  setMobileView("config");
}

async function ensureWriteAuth(actionLabel) {
  if (auth.write === null) await loadAuthState();
  if (auth.write === true || auth.write === null) return true;
  notifyAuthBlocked(actionLabel);
  return false;
}

function handleUnauthorized() {
  markReadOnly("missing");
  syncRealtimeChannel();
}

/* ---- 事件委托 ---- */
const ACTIONS = {
  "toggle-mac-panel": () => toggleMacPanel(),
  "start-crawl": () => startCrawl(),
  "import-torrent": () => importTorrent(),
  "status-filter": (el) => setStatusFilter(el.dataset.status || "all"),
  "clear-log": () => clearLog(),
  "select-all-visible": () => selectAllVisible(),
  "select-none": () => selectNone(),
  "reclassify-selected": () => reclassifySelected(),
  "download-selected": () => downloadSelected(),
  "open-clear-dialog": () => openClearDialog(),
  "cat-filter": (el) => setFilter(el.dataset.cat || "all"),
  "retry-latest-job": () => retryLatestJob(),
  "open-jobs-panel": () => openJobsPanel(),
  "dismiss-batch": () => dismissBatch(),
  "toggle-jobs-panel": () => toggleJobsPanel(),
  "prev-page": () => goToPage(currentPage - 1),
  "next-page": () => goToPage(currentPage + 1),
  "save-config": () => saveConfig(),
  "load-tracker-settings": () => loadTrackerSettings(),
  "refresh-trackers": () => refreshTrackers(),
  "mobile-view": (el) => setMobileView(el.dataset.view || "library"),
  "close-clear-dialog": () => closeClearDialog(),
  "clear-all": () => clearAll(),
};

const CHANGES = {
  "toggle-visible": (t) => toggleVisible(Boolean(t.checked)),
  "save-tracker-settings": () => saveTrackerSettings(),
  "sync-clear-confirm": () => syncClearConfirm(),
};

$("urlInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") startCrawl();
});
$("searchInput").addEventListener("input", (event) => {
  const prevQuery = itemState.query;
  itemState.setQuery(event.target.value);
  if (itemState.query !== prevQuery) pruneSelectionForFilterChange();
  resetPage();
  renderTable();
  if (serverPaged || serverFiltered) {
    clearTimeout(searchFetchTimer);
    searchFetchTimer = setTimeout(() => loadItems({ cursor: null }), 200);
  }
});
document.addEventListener("keydown", (event) => {
  if (
    event.key === "/" &&
    !["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName)
  ) {
    event.preventDefault();
    $("searchInput").focus();
  }
  if (event.key === "Escape") {
    if ($("clearDialog").open) closeClearDialog();
    closeMacPanel();
  }
  const chip = event.target?.closest?.("#statusFilterChip");
  if (chip && (event.key === "Enter" || event.key === " ")) {
    event.preventDefault();
    setStatusFilter("all");
  }
});
document.addEventListener("click", (event) => {
  if (!event.target.closest?.(".mac-status")) closeMacPanel();
  const retryBtn = event.target.closest?.("[data-retry-job]");
  if (retryBtn) {
    retryJob(retryBtn.dataset.retryJob, retryBtn);
    return;
  }
  const actionEl = event.target.closest?.("[data-action]");
  if (actionEl) ACTIONS[actionEl.dataset.action]?.(actionEl);
});
document.addEventListener("change", (event) => {
  const target = event.target;
  if (!target?.dataset) return;
  if (target.dataset.rowHash !== undefined) {
    toggleRow(target.dataset.rowHash, Boolean(target.checked));
    return;
  }
  CHANGES[target.dataset.change]?.(target);
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    stopFieldAnimation();
    return;
  }
  if (wsReconnectHalted && authMode() !== "readonly") {
    wsPreAuthFailures = 0;
    wsReconnectHalted = false;
    syncRealtimeChannel();
  } else if (ws && ws.readyState === WebSocket.OPEN && wsAuthed) {
    wsLastMessageAt = Date.now();
    try {
      ws.send("ping");
    } catch {
      /* 忽略 */
    }
  }
  checkStatus({ force: true });
  loadItems();
});

(async function boot() {
  initIcons();
  renderJobs();
  renderBatchBar();
  renderMacStatus();
  setStatusFilter("all");
  addLog("工作台已就绪", "info");
  await loadAuthState();
  loadConfig();
  loadCategories();
  checkStatus();
  loadItems();
})();
setInterval(() => {
  if (document.hidden) return;
  checkStatus();
  if (
    !pageNavInFlight &&
    (authMode() === "readonly" || !itemsLoadedOnce || itemsSyncPending)
  )
    loadItems();
}, 30000);
setInterval(refreshRelativeLabels, 10000);
setInterval(watchWs, 15000);
