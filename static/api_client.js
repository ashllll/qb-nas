/* API 客户端：把服务端的失败翻译成「人能用」的三件事——发生了什么、为什么、接下来做什么。
 *
 * 约定（项目「约定.md」第 2 条）：非 2xx 一律 {"detail": str, "code": str, "hint": str|null}。
 * 旧服务端只给 {"detail": "..."} 或纯文本/HTML 时也要能降级，绝不能把 401 说成「qB 离线」。
 * 任何情况下都不把 API Key 放进错误消息、日志或 DOM。
 */
(function exposeMagnetApiClient(global) {
  // 当服务端没有给 code/hint 时，按 HTTP 状态码兜底出「下一步做什么」。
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
    409: {
      code: "conflict",
      hint: "这条记录刚被别处改过；刷新后重试。",
    },
    422: {
      code: "validation_error",
      hint: "表单里有字段不符合要求，按提示改好再提交。",
    },
    429: {
      code: "rate_limited",
      hint: "请求太频繁了；等几秒再试。",
    },
    500: {
      code: "internal_error",
      hint: "NAS 上的服务出错了。重试一次；仍失败就把这条提示和发生时间发给维护者，并附上 NAS 日志里的同刻记录。",
    },
    502: {
      code: "upstream_unavailable",
      hint: "服务暂时不可用（可能 下载中心或采集服务离线）。稍等再试；持续出现请查 NAS 日志。",
    },
    503: {
      code: "service_unavailable",
      hint: "服务暂时不可用（可能 下载中心或采集服务离线）。稍等再试；持续出现请查 NAS 日志。",
    },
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
      // FastAPI 校验错误：[{loc: [...], msg: "Value error, ..."}]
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
    constructor({
      status = 0,
      code = "",
      detail = "",
      hint = "",
      cause = null,
    } = {}) {
      super(detail || "请求失败");
      this.name = "ApiError";
      this.status = status;
      this.code = code;
      this.hint = hint;
      this.cause = cause;
    }

    /* 给界面用的一句话：为什么 + 下一步 */
    get advice() {
      return this.hint || "";
    }

    /* 持久化到日志/界面标题时用，绝不带 key */
    describe() {
      const head = this.status
        ? `HTTP ${this.status} · ${this.code}`
        : this.code;
      return this.hint
        ? `${this.message}（${head}；${this.hint}）`
        : `${this.message}（${head}）`;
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

    /* N23：浏览器零密钥。这里没有 getKey/setKey，也不碰任何浏览器存储：
       授权由服务端按访问模式判定（见 utils/auth.py），key 只属于程序通道。 */
    headers(extra = {}) {
      return { ...extra };
    }

    /* 网络层失败统一出口：区分调用方主动取消、单请求超时与真实网络离线。 */
    _networkError(
      cause,
      {
        callerAborted = false,
        timedOut = false,
        timeoutMs = 0,
        reportNetworkError = true,
      } = {}
    ) {
      if (callerAborted && !timedOut) {
        return new ApiError({
          status: 0,
          code: "aborted",
          detail: "请求已取消",
          hint: "",
          cause,
        });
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
      if (!timedOut && reportNetworkError) {
        this.onNetworkError(error);
      }
      return error;
    }

    /* 组合超时信号与外部 AbortSignal：优先使用原生 AbortSignal.timeout + AbortSignal.any，
       低版本 Safari (< 17.4) 优雅回退并在 finally 彻底卸载事件监听器杜绝泄漏。 */
    _composeSignal(signal, timeoutMs) {
      let timedOut = false;
      const supportsNative =
        typeof AbortSignal !== "undefined" &&
        typeof AbortSignal.timeout === "function" &&
        typeof AbortSignal.any === "function";

      if (supportsNative && timeoutMs > 0) {
        const timeoutSignal = AbortSignal.timeout(timeoutMs);
        const combined = signal
          ? AbortSignal.any([signal, timeoutSignal])
          : timeoutSignal;
        return {
          signal: combined,
          isTimedOut: () => timeoutSignal.aborted,
          cleanup: () => {},
        };
      }

      if (!signal && !(timeoutMs > 0)) {
        return {
          signal: undefined,
          isTimedOut: () => false,
          cleanup: () => {},
        };
      }

      const controller = new AbortController();
      let timer = null;
      if (timeoutMs > 0) {
        timer = setTimeout(() => {
          timedOut = true;
          controller.abort(new DOMException("Timeout", "TimeoutError"));
        }, timeoutMs);
      }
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
          if (signal && onCallerAbort) {
            signal.removeEventListener("abort", onCallerAbort);
          }
        },
      };
    }

    async fetch(url, options = {}) {
      const {
        timeoutMs = this.timeoutMs,
        signal,
        reportNetworkError = true,
        ...rest
      } = options;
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
        const isTimeout =
          composed.isTimedOut() || (cause && cause.name === "TimeoutError");
        const callerAborted = Boolean(signal && signal.aborted);
        throw this._networkError(cause, {
          callerAborted,
          timedOut: isTimeout,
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
          data = null; // 代理返回的 HTML/纯文本错误页
        }
      }

      if (!response.ok) {
        const body = data && typeof data === "object" ? data : {};
        const fallback = fallbackFor(response.status);
        const bodyDetail = messageFromDetail(body.detail);
        let detail =
          bodyDetail ||
          (typeof body.message === "string" && body.message) ||
          (text && !data && response.status !== 500
            ? text.slice(0, 200)
            : "") ||
          `${response.status} ${response.statusText || "请求失败"}`.trim();
        let code = String(body.code || fallback.code || "");
        let hint = body.hint || fallback.hint;
        if (response.status === 401) {
          // 旧服务端只回 "Invalid or missing API key"：对用户没有信息量，
          // 换成能说给用户听的「这台设备只读」。这是授权，不是故障。
          const legacy =
            !body.code && /invalid or missing api key/i.test(bodyDetail);
          if (!bodyDetail || legacy) detail = "这台设备当前没有写权限（只读）";
          code = body.code || "api_key_missing";
          hint =
            body.hint ||
            "只读浏览不受影响；要写操作请在局域网内直接打开 NAS 页面。";
        }
        const error = new ApiError({
          status: response.status,
          code,
          detail,
          hint,
        });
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
