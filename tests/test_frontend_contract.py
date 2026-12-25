from pathlib import Path


def test_app_mounts_static_assets():
    from starlette.routing import Mount

    from magnet_harvester.main import app

    static_mounts = [
        route for route in app.routes if isinstance(route, Mount) and route.path == "/static"
    ]
    assert len(static_mounts) == 1


def test_aria2_secret_is_persisted_without_frontend_echo():
    html = Path("static/index.html").read_text(encoding="utf-8")
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    assert 'placeholder="留空保持已保存密钥"' in html
    assert "密钥仅保存在服务端，不会回显" in html
    assert "aria2_secret_configured" in app_js
    assert "if (password) payload.aria2_secret = password;" in app_js


def test_frontend_throttles_transient_download_center_logs_but_keeps_real_failures():
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    assert "LOG_DEDUPE_WINDOW_MS" in app_js
    assert '"qbit-transient-retry"' in app_js
    # 无 error_msg 的兜底文案不得承诺「正在重试」（同步层只报告状态，无自动重试）
    assert "下载中心状态异常，请在下载中心中检查该任务" in app_js
    assert "正在重试" not in app_js
    assert "下载失败 · ${name} · ${msg.error_msg}" in app_js


def test_frontend_handles_crawl_error_and_sends_ws_heartbeat():
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    # crawl_error 分支存在，且复位爬取状态
    assert 'case "crawl_error"' in app_js
    assert "setCrawling(false)" in app_js
    # error 分支兼容 msg/message 字段；crawl_error 对嵌套 dict 的 msg 做类型守卫
    assert "msg.msg || msg.message" in app_js
    assert 'typeof msg.msg === "string"' in app_js
    # ReconnectingWebSocket（partysocket/ws）且禁队列防 ping 抢跑 auth 首帧
    assert "ReconnectingWebSocket" in app_js
    assert "maxEnqueuedMessages: 0" in app_js
    assert "connectionTimeout: 10000" in app_js
    # 30s 心跳：发送文本 ping（仅认证后）并在 close/reconnect 清理
    assert 'sock.send("ping")' in app_js
    assert "30000" in app_js
    assert "clearInterval(heartbeatTimer)" in app_js
    # P3-3：下载异常兜底使用统一 "warn" 级别（对齐 styles.css .log-msg.warn）
    assert 'level === "warn"' in app_js
    assert '下载中心状态异常，请在下载中心中检查该任务 · ${name}`, "warn"' in app_js


def test_frontend_handles_crawl_progress_event():
    """前端 progress 分支必须处理 crawl_progress（as_dict 剥离 data type 键后的事件类型）。"""
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    assert 'case "crawl_progress"' in app_js
    assert 'case "progress"' not in app_js  # 旧依赖 data 覆盖行为的分支已移除
