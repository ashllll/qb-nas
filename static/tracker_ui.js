/* Tracker 自动更新 UI 控制器（P2-9）：
 * - 统一走 MagnetTime 格式化 UTC 时间戳（不直接调本地 Date.toLocaleString）
 * - 声明式控制全部交互状态：disabled = busy || readonly || !known
 * - 按钮忙碌态走标准 data-busy="true" 与 aria-busy="true"
 * - 异常统一上报 reportError() 与 addLog()，不再静默吞错
 */
(function exposeMagnetTrackerUI(global) {
  function formatTrackerTime(value) {
    if (!value) return "暂无";
    if (global.MagnetTime && typeof global.MagnetTime.clock === "function") {
      return global.MagnetTime.clock(value) || "暂无";
    }
    const ms = Date.parse(value);
    return Number.isFinite(ms) ? new Date(ms).toLocaleString() : "暂无";
  }

  function createTrackerController(deps = {}) {
    const getDoc = () => deps.document || global.document;
    const getApi = () => deps.apiClient || global.apiClient;
    const ensureAuth = (label) =>
      deps.ensureWriteAuth
        ? deps.ensureWriteAuth(label)
        : global.ensureWriteAuth
          ? global.ensureWriteAuth(label)
          : Promise.resolve(true);
    const isReadOnly = () => {
      if (typeof deps.isReadOnly === "function")
        return Boolean(deps.isReadOnly());
      if (typeof global.authMode === "function")
        return global.authMode() === "readonly";
      return false;
    };
    const setBusyButton = (button, busy, label = "") => {
      if (typeof deps.setButtonBusy === "function") {
        deps.setButtonBusy(button, busy, label);
        return;
      }
      if (typeof global.setButtonBusy === "function") {
        global.setButtonBusy(button, busy, label);
        return;
      }
      if (!button) return;
      button.disabled = Boolean(busy);
      if (button.dataset) button.dataset.busy = busy ? "true" : "false";
      if (typeof button.setAttribute === "function") {
        button.setAttribute("aria-busy", busy ? "true" : "false");
      }
    };
    const onError = (error, opts) => {
      if (typeof deps.reportError === "function") {
        deps.reportError(error, opts);
      } else if (typeof global.reportError === "function") {
        global.reportError(error, opts);
      } else if (typeof deps.addLog === "function") {
        deps.addLog(
          `${opts?.context || "Tracker 操作失败"}：${error?.message || error}`,
          "error"
        );
      } else if (typeof global.addLog === "function") {
        global.addLog(
          `${opts?.context || "Tracker 操作失败"}：${error?.message || error}`,
          "error"
        );
      }
    };

    let known = false;
    let busy = false;

    function syncControls() {
      const doc = getDoc();
      if (!doc) return;
      const readonly = isReadOnly();
      const toggle = doc.getElementById("trackerEnabled");
      const refreshBtn = doc.getElementById("refreshTrackersBtn");
      const reloadBtn = doc.getElementById("reloadTrackersBtn");
      if (toggle) toggle.disabled = busy || readonly || !known;
      if (refreshBtn) refreshBtn.disabled = busy || readonly || !known;
      if (reloadBtn) reloadBtn.disabled = busy;
    }

    function render(data) {
      const doc = getDoc();
      known = true;
      const input = doc.getElementById("trackerEnabled");
      if (input) {
        input.indeterminate = false;
        input.checked = Boolean(data.enabled);
      }
      const state = data.enabled ? "已开启" : "已关闭";
      const statusEl = doc.getElementById("trackerStatus");
      if (statusEl) {
        statusEl.textContent =
          `${state} · 缓存 ${data.count} 条\n最近成功：${formatTrackerTime(data.last_success)}\n下次刷新：${formatTrackerTime(data.next_refresh)}` +
          (data.last_error ? `\n更新提示：${data.last_error}` : "");
      }
      const sources = Array.isArray(data.sources)
        ? data.sources
        : data.source
          ? [data.source]
          : [];
      const sourceEl = doc.getElementById("trackerSource");
      if (sourceEl) {
        sourceEl.textContent = `来源：${sources.join("；")}`;
      }
      syncControls();
    }

    async function read(message = "", { silent = false } = {}) {
      const doc = getDoc();
      try {
        render(
          await getApi().fetch("/api/trackers", { reportNetworkError: false })
        );
        if (message) {
          const statusEl = doc.getElementById("trackerStatus");
          if (statusEl) {
            statusEl.textContent += `\n${message}；已重新读取服务端状态。`;
          }
        }
        return true;
      } catch (error) {
        known = false;
        const input = doc.getElementById("trackerEnabled");
        if (input) input.indeterminate = true;
        const statusEl = doc.getElementById("trackerStatus");
        if (statusEl) {
          statusEl.textContent = `${message ? message + "；" : ""}当前状态未确认：${error.message}。请点击「读取状态」核对，不要据此判断保存失败或重试写入。`;
        }
        syncControls();
        if (!silent) {
          onError(error, {
            context: "读取 Tracker 状态失败",
            key: "tracker:read",
          });
        }
        return false;
      }
    }

    async function load() {
      if (busy) return false;
      busy = true;
      syncControls();
      try {
        return await read("", { silent: true });
      } finally {
        busy = false;
        syncControls();
      }
    }

    async function save() {
      const doc = getDoc();
      const input = doc.getElementById("trackerEnabled");
      const enabled = Boolean(input && input.checked);
      if (busy) {
        if (input) input.checked = !enabled;
        return false;
      }
      busy = true;
      syncControls();
      try {
        if (!(await ensureAuth("保存 Tracker 设置"))) {
          if (input) input.checked = !enabled;
          return false;
        }
        render(
          await getApi().fetch("/api/trackers", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled }),
            timeoutMs: 60000,
          })
        );
        return true;
      } catch (error) {
        onError(error, {
          context: "保存 Tracker 设置失败",
          key: "tracker:save",
        });
        await read(`保存请求未正常返回：${error.message}`, { silent: true });
        return false;
      } finally {
        busy = false;
        syncControls();
      }
    }

    async function refresh() {
      if (busy || !known) return false;
      const doc = getDoc();
      const button = doc.getElementById("refreshTrackersBtn");
      busy = true;
      setBusyButton(button, true, "刷新中");
      syncControls();
      try {
        if (!(await ensureAuth("刷新 Tracker"))) return false;
        render(
          await getApi().fetch("/api/trackers/refresh", {
            method: "POST",
            timeoutMs: 60000,
          })
        );
        return true;
      } catch (error) {
        onError(error, {
          context: "刷新 Tracker 失败",
          key: "tracker:refresh",
        });
        await read(`刷新请求未正常返回：${error.message}`, { silent: true });
        return false;
      } finally {
        busy = false;
        setBusyButton(button, false);
        syncControls();
      }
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
