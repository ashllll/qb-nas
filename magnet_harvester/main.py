"""Magnet Harvester v3.0 — app entrypoint and lifespan assembly."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from magnet_harvester.api.error_contract import install_error_handlers
from magnet_harvester.api.ingest_routes import router as ingest_router
from magnet_harvester.api.pages import STATIC_DIR, router as pages_router
from magnet_harvester.api.routes import router as api_router
from magnet_harvester.api.security import (
    install_host_guard,
    install_origin_guard,
    install_security_headers,
)
from magnet_harvester.api.websocket import router as ws_router
from magnet_harvester.assembly import build_runtime
from magnet_harvester.config import settings
from magnet_harvester.logger import configure_logging
from magnet_harvester.version import get_version

log = logging.getLogger(__name__)


def _configure_cors(app: FastAPI) -> None:
    """在应用启动前配置 CORS 中间件（与 auth._configured_origins 同步 .rstrip('/')）。"""
    cors_origins = [
        o.strip().rstrip("/") for o in settings.CORS_ALLOWED_ORIGINS.split(",") if o.strip()
    ]
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_methods=["*"],
            allow_headers=["*"],
        )


# ═══════════════════════════════════════════════════
# Lifespan
# ═══════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging(
        level=settings.LOG_LEVEL,
        log_file=settings.LOG_FILE or None,
    )
    settings.validate_security_posture()

    runtime = build_runtime()
    app.state.ctx = runtime.ctx
    # 启动步骤内部已各自降级（爬虫/qB/续跑失败只退掉对应功能）；走到这里还抛异常，
    # 说明后台同步循环起不来——带着「页面正常但永不同步」的状态跑，比启动失败更难查。
    await runtime.start()

    # 下载中心桥接连接检查（可降级：离线时服务仍可运行）。
    # 限时 3 秒：桥接离线时 ping 会内部重试十几秒，启动不该被它拖住。
    qbit_ok = False
    try:
        qbit_ok = await asyncio.wait_for(runtime.ctx.core.qbit.ping(), timeout=3.0)
    except Exception:
        log.warning("下载中心桥接连接检查失败（降级运行：入库照常，手动下载需下载中心在线）")

    disk_info = settings.check_disk_space()
    log.info(
        f"Scrapling Spider 已就绪 | 下载中心: {'在线' if qbit_ok else '离线'} "
        f"| 本地分类器就绪 | 磁盘: {disk_info.get('free_gb', '?')}GB"
    )

    yield

    await runtime.stop()
    log.info("服务已关闭")


_APP_VERSION = get_version()
app = FastAPI(title=f"Magnet Harvester v{_APP_VERSION}", version=_APP_VERSION, lifespan=lifespan)

# 约定第 2 条：非 2xx 一律 {detail, code, hint}（401 要分清缺失/不对）
install_error_handlers(app)
# 精确 Starlette LIFO 注册顺序（由内到外）：
# 1. OriginGuardMiddleware（最内）
# 2. CORSMiddleware（中：允许白名单 Origin 正常携带 ACAO 并响应 401/错误）
# 3. HostGuardMiddleware（次外：含 OPTIONS 预检与所有请求先验 Host 防 DNS rebinding）
# 4. SecurityHeadersMiddleware（最外：确保 403/404 也携带严格 CSP）
install_origin_guard(app)
_configure_cors(app)
install_host_guard(app)
install_security_headers(app)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(pages_router)
app.include_router(api_router)
app.include_router(ingest_router)
app.include_router(ws_router)


if __name__ == "__main__":
    import uvicorn

    from magnet_harvester.logger import uvicorn_log_config

    trusted_proxies = settings.TRUSTED_PROXY_IPS.strip()
    uvicorn.run(
        "magnet_harvester.main:app",
        host=settings.SERVICE_HOST,
        port=settings.SERVICE_PORT,
        reload=False,
        proxy_headers=bool(trusted_proxies),
        forwarded_allow_ips=trusted_proxies or "127.0.0.1",
        log_config=uvicorn_log_config(),
    )
