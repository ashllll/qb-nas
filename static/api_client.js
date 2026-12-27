/* API 客户端：把服务端的失败翻译成「人能用」的三件事——发生了什么、为什么、接下来做什么。
 * 约定（《约定.md》第 2 条）：非 2xx 一律 {"detail": str, "code": str, "hint": str|null}。
 * 任何情况下都不把 API Key 放进错误消息、日志或 DOM。
 */
(function exposeMagnetApiClient(global) {
  const UNAVAILABLE_HINT =
    "服务暂时不可用（可能 下载中心或采集服务离线）。稍等再试；持续出现请查 NAS 日志。";
  const FALLBACK = {
    400: {
      code: "bad_request",
      hint: "请求没被接受。刷新页面后重试；如果一直出现，把这条提示交给维护者。",
    },
    401: {
      code: "api_key_missing",
      hint: "这台设备当前只读（NAS 要求 API Key）。只读浏览不受影响；程序调用请带 X-API-Key。",
    },
    403: {
      code: "forbidden",
      hint: "这个请求被服务端拒绝了：确认是从 NAS 页面本身发起的、地址是这台 NAS。",
    },
    404: {
      code: "not_found",
      hint: "这项资源或任务已经不存在了；刷新列表看看最新状态。",
    },
    409: { code: "conflict", hint: "这条记录刚被别处改过；刷新后重试。" },
    422: {
      code: "validation_error",
      hint: "表单里有字段不符合要求，按提示改好再提交。",
    },
    429: { code: "rate_limited", hint: "请求太频繁了；等几秒再试。" },
    500: {
      code: "internal_error",
      hint: "NAS 上的服务出错了。重试一次；仍失败就把这条提示和发生时间发给维护者，并附上 NAS 日志里的同刻记录。",
    },
    502: { code: "upstream_unavailable", hint: UNAVAILABLE_HINT },
    503: { code: "service_unavailable", hint: UNAVAILABLE_HINT },
    504: {
      code: "upstream_timeout",
      hint: "上游超时。检查下载中心桥接是否在线，稍后重试。",
    },
  };

  function fallbackFor(status) {
    return (
      FALLBACK[status] || {
        code: status ? `http_${status}` : "unknown",
        hint: "重试一次；仍失败就把这条提示和发生时间发给维护者。",
      }
    );
  }

  function messageFromDetail(detail) {
    if (typeof detail === "string") return detail.trim();
    if (Array.isArray(detail)) {
      const parts = detail
        .map((item) => {
          if (!item || typeof item !== "object") return "";
          const field = Array.isArray(item.loc)
            ? item.loc.filter((part) => part !== "body").join(".")
            : "";
          const msg = String(item.msg || "").replace(/^Value error,\s*/, "");
          return field ? `${field}：${msg}` : msg;
        })
        .filter(Boolean);
      if (parts.length) return `参数校验失败：${parts.join("；")}`;
    }
    if (detail && typeof detail === "object") {
      return messageFromDetail(detail.message || detail.detail);
    }
    return "";
  }

  class ApiError extends Error {
    constructor({ status = 0, code = "", detail = "", hint = "", cause = null } = {}) {
      super(detail || "请求失败");
      this.name = "ApiError";
      this.status = status;
      this.code = code;
      this.hint = hint;
      this.cause = cause;
    }

    describe() {
      const head = this.status ? `HTTP ${this.status} · ${this.code}` : this.code;
      return this.hint ? `${this.message}（${head}；${this.hint}）` : `${this.message}（${head}）`;
    }
  }

  class MagnetApiClient {
    constructor({
      onUnauthorized = () => {},
      onNetworkError = () => {},
      timeoutMs = 10000,
    } = {}) {
      this.onUnauthorized = onUnauthorized;
      this.onNetworkError = onNetworkError;
      this.timeoutMs = timeoutMs;
      this.requestCount = 0;
    }

    /* N23：浏览器零密钥，不碰任何浏览器存储。 */
    headers(extra = {}) {
      return { ...extra };
    }

    _networkError(
      cause,
      { callerAborted = false, timedOut = false, timeoutMs = 0, reportNetworkError = true } = {}
    ) {
      if (callerAborted && !timedOut) {
        return new ApiError({ status: 0, code: "aborted", detail: "请求已取消", hint: "", cause });
      }
      const error = new ApiError({
        status: 0,
        code: timedOut ? "request_timeout" : "network_unreachable",
        detail: timedOut ? "NAS 响应超时" : "连不上 NAS",
        hint: timedOut
          ? `请求超过 ${timeoutMs} 毫秒没有响应；检查 NAS 是否繁忙或网络是否中断，稍后重试。`
          : `检查 NAS 是否在线、${global.location.host || "服务地址"} 是否可达；网络恢复后页面会自动重连。`,
        cause,
      });
      if (!timedOut && reportNetworkError) this.onNetworkError(error);
      return error;
    }

    /* 优先原生 AbortSignal.timeout + AbortSignal.any；低版本 Safari (<17.4) 回退并卸载监听器。 */
    _composeSignal(signal, timeoutMs) {
      let timedOut = false;
      if (
        timeoutMs > 0 &&
        typeof AbortSignal !== "undefined" &&
        typeof AbortSignal.timeout === "function" &&
        typeof AbortSignal.any === "function"
      ) {
        const timeoutSignal = AbortSignal.timeout(timeoutMs);
        return {
          signal: signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal,
          isTimedOut: () => timeoutSignal.aborted,
          cleanup: () => {},
        };
      }
      if (!signal && !(timeoutMs > 0)) {
        return { signal: undefined, isTimedOut: () => false, cleanup: () => {} };
      }

      const controller = new AbortController();
      const timer =
        timeoutMs > 0
          ? setTimeout(() => {
              timedOut = true;
              controller.abort(new DOMException("Timeout", "TimeoutError"));
            }, timeoutMs)
          : null;
      let onCallerAbort = null;
      if (signal) {
        if (signal.aborted) {
          controller.abort(signal.reason);
        } else {
          onCallerAbort = () => controller.abort(signal.reason);
          signal.addEventListener("abort", onCallerAbort, { once: true });
        }
      }
      return {
        signal: controller.signal,
        isTimedOut: () => timedOut,
        cleanup: () => {
          if (timer) clearTimeout(timer);
          if (signal && onCallerAbort) signal.removeEventListener("abort", onCallerAbort);
        },
      };
    }

    async fetch(url, options = {}) {
      const { timeoutMs = this.timeoutMs, signal, reportNetworkError = true, ...rest } = options;
      this.requestCount += 1;
      const composed = this._composeSignal(signal, timeoutMs);
      let response;
      let text;
      try {
        response = await global.fetch(url, {
          ...rest,
          headers: this.headers(rest.headers || {}),
          signal: composed.signal,
        });
        text = await response.text();
      } catch (cause) {
        throw this._networkError(cause, {
          callerAborted: Boolean(signal && signal.aborted),
          timedOut: composed.isTimedOut() || (cause && cause.name === "TimeoutError"),
          timeoutMs,
          reportNetworkError,
        });
      } finally {
        composed.cleanup();
      }
      let data = null;
      if (text) {
        try {
          data = JSON.parse(text);
        } catch {
          data = null;
        }
      }

      if (!response.ok) {
        const body = data && typeof data === "object" ? data : {};
        const fallback = fallbackFor(response.status);
        const bodyDetail = messageFromDetail(body.detail);
        let detail =
          bodyDetail ||
          (typeof body.message === "string" && body.message) ||
          (text && !data && response.status !== 500 ? text.slice(0, 200) : "") ||
          `${response.status} ${response.statusText || "请求失败"}`.trim();
        let code = String(body.code || fallback.code || "");
        let hint = body.hint || fallback.hint;
        if (response.status === 401) {
          const legacy = !body.code && /invalid or missing api key/i.test(bodyDetail);
          if (!bodyDetail || legacy) detail = "这台设备当前没有写权限（只读）";
          code = body.code || "api_key_missing";
          hint = body.hint || "只读浏览不受影响；要写操作请在局域网内直接打开 NAS 页面。";
        }
        const error = new ApiError({ status: response.status, code, detail, hint });
        if (response.status === 401) this.onUnauthorized(error);
        throw error;
      }
      return data === null ? {} : data;
    }
  }

  MagnetApiClient.ApiError = ApiError;
  MagnetApiClient.fallbackFor = fallbackFor;
  global.MagnetApiClient = MagnetApiClient;
})(window);
