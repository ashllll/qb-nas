/* Tracker 自动更新 UI 控制器（P2-9）：
 * - 统一走 MagnetTime 格式化 UTC 时间戳
 * - 声明式控制全部交互状态：disabled = busy || readonly || !known
 * - 按钮忙碌态走标准 data-busy="true" 与 aria-busy="true"
 */
(function exposeMagnetTrackerUI(global) {
  function formatTrackerTime(value) {
    if (!value) return "暂无";
    if (global.MagnetTime?.clock) return global.MagnetTime.clock(value) || "暂无";
    const ms = Date.parse(value);
    return Number.isFinite(ms) ? new Date(ms).toLocaleString() : "暂无";
  }

  function createTrackerController(deps = {}) {
    const docOf = () => deps.document || global.document;
    const apiOf = () => deps.apiClient || global.apiClient;
    const ensureAuth = (label) =>
      (deps.ensureWriteAuth || global.ensureWriteAuth)?.(label) ?? Promise.resolve(true);
    const isReadOnly = () =>
      typeof deps.isReadOnly === "function"
        ? Boolean(deps.isReadOnly())
        : typeof global.authMode === "function" && global.authMode() === "readonly";
    const setBusy = (button, state, label = "") => {
      const fn = deps.setButtonBusy || global.setButtonBusy;
      if (typeof fn === "function") return fn(button, state, label);
      if (!button) return;
      button.disabled = Boolean(state);
      if (button.dataset) button.dataset.busy = state ? "true" : "false";
      if (typeof button.setAttribute === "function") {
        button.setAttribute("aria-busy", state ? "true" : "false");
      }
    };
    const onError = (error, opts) => {
      const report = deps.reportError || global.reportError;
      if (typeof report === "function") return report(error, opts);
      const log = deps.addLog || global.addLog;
      if (typeof log === "function") {
        log(`${opts?.context || "Tracker 操作失败"}：${error?.message || error}`, "error");
      }
    };

    let known = false;
    let busy = false;

    function syncControls() {
      const doc = docOf();
      if (!doc) return;
      const locked = busy || isReadOnly() || !known;
      const toggle = doc.getElementById("trackerEnabled");
      const refreshBtn = doc.getElementById("refreshTrackersBtn");
      const reloadBtn = doc.getElementById("reloadTrackersBtn");
      if (toggle) toggle.disabled = locked;
      if (refreshBtn) refreshBtn.disabled = locked;
      if (reloadBtn) reloadBtn.disabled = busy;
    }

    function render(data) {
      const doc = docOf();
      known = true;
      const input = doc.getElementById("trackerEnabled");
      if (input) {
        input.indeterminate = false;
        input.checked = Boolean(data.enabled);
      }
      const statusEl = doc.getElementById("trackerStatus");
      if (statusEl) {
        statusEl.textContent =
          `${data.enabled ? "已开启" : "已关闭"} · 缓存 ${data.count} 条\n` +
          `最近成功：${formatTrackerTime(data.last_success)}\n` +
          `下次刷新：${formatTrackerTime(data.next_refresh)}` +
          (data.last_error ? `\n更新提示：${data.last_error}` : "");
      }
      const sourceEl = doc.getElementById("trackerSource");
      if (sourceEl) {
        const sources = Array.isArray(data.sources)
          ? data.sources
          : data.source
            ? [data.source]
            : [];
        sourceEl.textContent = `来源：${sources.join("；")}`;
      }
      syncControls();
    }

    async function read(message = "", { silent = false } = {}) {
      const doc = docOf();
      try {
        render(await apiOf().fetch("/api/trackers", { reportNetworkError: false }));
        const statusEl = message && doc.getElementById("trackerStatus");
        if (statusEl) statusEl.textContent += `\n${message}；已重新读取服务端状态。`;
        return true;
      } catch (error) {
        known = false;
        const input = doc.getElementById("trackerEnabled");
        if (input) input.indeterminate = true;
        const statusEl = doc.getElementById("trackerStatus");
        if (statusEl) {
          statusEl.textContent = `${message ? `${message}；` : ""}当前状态未确认：${error.message}。请点击「读取状态」核对，不要据此判断保存失败或重试写入。`;
        }
        syncControls();
        if (!silent) onError(error, { context: "读取 Tracker 状态失败", key: "tracker:read" });
        return false;
      }
    }

    async function runOp(fn, { button = null, busyLabel = "" } = {}) {
      busy = true;
      if (button) setBusy(button, true, busyLabel);
      syncControls();
      try {
        return await fn();
      } finally {
        busy = false;
        if (button) setBusy(button, false);
        syncControls();
      }
    }

    async function load() {
      if (busy) return false;
      return runOp(() => read("", { silent: true }));
    }

    async function save() {
      const input = docOf().getElementById("trackerEnabled");
      const enabled = Boolean(input && input.checked);
      if (busy) {
        if (input) input.checked = !enabled;
        return false;
      }
      return runOp(async () => {
        try {
          if (!(await ensureAuth("保存 Tracker 设置"))) {
            if (input) input.checked = !enabled;
            return false;
          }
          render(
            await apiOf().fetch("/api/trackers", {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ enabled }),
              timeoutMs: 60000,
            })
          );
          return true;
        } catch (error) {
          onError(error, { context: "保存 Tracker 设置失败", key: "tracker:save" });
          await read(`保存请求未正常返回：${error.message}`, { silent: true });
          return false;
        }
      });
    }

    async function refresh() {
      if (busy || !known) return false;
      const button = docOf().getElementById("refreshTrackersBtn");
      return runOp(
        async () => {
          try {
            if (!(await ensureAuth("刷新 Tracker"))) return false;
            render(
              await apiOf().fetch("/api/trackers/refresh", {
                method: "POST",
                timeoutMs: 60000,
              })
            );
            return true;
          } catch (error) {
            onError(error, { context: "刷新 Tracker 失败", key: "tracker:refresh" });
            await read(`刷新请求未正常返回：${error.message}`, { silent: true });
            return false;
          }
        },
        { button, busyLabel: "刷新中" }
      );
    }

    return {
      render,
      read,
      load,
      save,
      refresh,
      syncControls,
      isKnown: () => known,
      isBusy: () => busy,
    };
  }

  global.MagnetTrackerUI = { createTrackerController, formatTrackerTime };
})(typeof window !== "undefined" ? window : globalThis);
