"""采集中心入口 API（Mac → NAS）。

- ``POST /api/v1/ingest``：Mac 上报磁力或网址，幂等（event_id），解析分类后自动提交下载。
- ``GET  /api/v1/health``：菜单栏看在线（不需要 key，不含任何凭据信息）。
- ``GET  /api/v1/status``：最近条目/任务/最后收到时间，给菜单栏和页面看「最近结果」。
- ``GET  /api/v1/jobs``、``GET /api/v1/jobs/{id}``、``POST /api/v1/jobs/{id}/retry``：
  抓取任务列表、单条详情、手动重试。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from magnet_harvester.config import settings
from magnet_harvester.context.app_context import AppContext, get_context
from magnet_harvester.models import IngestRequest
from magnet_harvester.services.probe import CachedProbe
from magnet_harvester.utils.auth import require_api_key
from magnet_harvester.utils.torrent import MAX_TORRENT_BYTES
from magnet_harvester.version import get_version

log = logging.getLogger(__name__)

router = APIRouter()

SERVICE_VERSION = get_version()


def _probe_for(ctx: AppContext) -> CachedProbe:
    """从 DI 容器读取共享探针，杜绝模块级可变全局在热替换/多实例间状态撕裂。"""
    probe = getattr(ctx.runtime, "qbit_probe", None)
    if probe is None:
        probe = CachedProbe(ttl=10.0, timeout=1.5)
        ctx.runtime.qbit_probe = probe
    return probe


async def _qbit_ok(ctx: AppContext) -> bool:
    return await _probe_for(ctx).read(ctx.core.qbit.ping)


async def _qbit_status(ctx: AppContext) -> dict:
    """qB 可用性 + 失败原因。"""
    probe = _probe_for(ctx)
    ok = await probe.read(ctx.core.qbit.ping)
    reason = ""
    if not ok:
        try:
            reason = str(getattr(ctx.core.qbit, "last_error", "") or "")
        except Exception:
            reason = ""
        reason = reason.strip()[:200]
    if not reason:
        reason = str(getattr(probe, "last_reason", "") or "")
    return {
        "ok": ok,
        "reason": reason or None,
        "hint": None
        if ok
        else "检查「连接设置」里的 RPC 地址与密钥，以及桥接状态页中飞牛下载中心的连通性。",
    }


def _ingest_service(ctx: AppContext):
    service = getattr(ctx.app_services, "ingest", None)
    if service is None:
        raise HTTPException(status_code=503, detail="采集服务未就绪")
    return service


def _crawler_ready(ctx: AppContext) -> bool:
    return bool(getattr(ctx.core.crawler, "_started", False))


def _store_backend_label() -> str:
    return settings.STORE_BACKEND


@router.post("/api/v1/ingest/torrent", dependencies=[Depends(require_api_key)])
async def ingest_torrent(
    request: Request,
    url: str | None = Query(default=None, max_length=8192),
    auto_download: bool = False,
    ctx: AppContext = Depends(get_context),
) -> dict:
    """上传原始 torrent 字节或指定种子 URL；显式选择后提交到下载中心。"""
    service = _ingest_service(ctx)
    actions = ctx.app_services.action_executor
    if auto_download and actions is None:
        raise HTTPException(status_code=503, detail="下载服务未就绪")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_TORRENT_BYTES:
            raise HTTPException(status_code=413, detail="种子文件超过 4 MiB 限制")
        data.extend(chunk)
    if url is not None and data:
        raise HTTPException(status_code=422, detail="种子文件和种子链接只能选择一种")
    if url is not None:
        result = await service.ingest_torrent_url(url, source="ui")
    else:
        result = await service.ingest_torrent_bytes(bytes(data), source="ui")
    if not result.get("ok"):
        raise HTTPException(status_code=422, detail=result.get("reason") or "种子不可用")
    if auto_download and actions is not None:
        result["download"] = await actions.download([result["item_id"]])
    return result


@router.post("/api/v1/ingest")
async def ingest_event(
    req: IngestRequest,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    """接收 Mac 上报的磁力或网址。

    返回 ``{"ok":true,"status":"accepted"|"duplicate"|"rejected","item_id","job_id","reason"}``。
    业务性拒绝（不是磁力、网址不安全）也返回 200，让 Mac 代理能显示原因而不是当成网络故障。
    """
    service = _ingest_service(ctx)
    try:
        result = await service.handle_event(req, source="mac")
    except Exception:
        log.exception("入库失败 kind=%s", req.kind)
        raise HTTPException(status_code=503, detail="入库失败，请查看 NAS 日志")
    return result


@router.get("/api/v1/health")
async def health_v1(ctx: AppContext = Depends(get_context)):
    """给菜单栏看在线；不含凭据，不需要 key。"""
    store_ok = True
    try:
        await ctx.core.store.count()
    except Exception:
        store_ok = False
    return {
        "ok": store_ok,
        "version": SERVICE_VERSION,
        "store": {"backend": _store_backend_label(), "ok": store_ok},
        "qbit": await _qbit_status(ctx),
        "crawler": {"ok": _crawler_ready(ctx)},
    }


@router.get("/api/v1/status")
async def status_v1(
    jobs: int = Query(10, ge=0, le=50),
    ctx: AppContext = Depends(get_context),
):
    """最近结果：条目/任务/上报事件 + qB、爬虫可用性。

    只读开放：页面首屏必须能显示真实状态，不能因为「这个浏览器没钥匙」就
    把 qB/采集/Mac 上报说成故障。写入口（ingest/jobs/retry）仍要 key。
    """
    service = _ingest_service(ctx)
    snapshot = await service.status_snapshot(jobs_limit=jobs)
    snapshot.update(
        {
            "version": SERVICE_VERSION,
            "store": {"backend": _store_backend_label()},
            "qbit": await _qbit_status(ctx),
            "crawler": {"ok": _crawler_ready(ctx)},
            "items_total": await ctx.core.store.count(),
        }
    )
    return snapshot


@router.get("/api/v1/jobs")
async def list_jobs(
    limit: int = Query(20, ge=1, le=100),
    status: Optional[str] = Query(None),
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    service = _ingest_service(ctx)
    return {
        "counts": await service.job_counts(),
        "jobs": await service.list_jobs(limit=limit, status=status),
    }


@router.get("/api/v1/jobs/{job_id}")
async def get_job(
    job_id: str,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    service = _ingest_service(ctx)
    job = await service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@router.post("/api/v1/jobs/{job_id}/retry")
async def retry_job(
    job_id: str,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    service = _ingest_service(ctx)
    result = await service.retry_job(job_id)
    if not result.get("ok"):
        status_val = result.get("status")
        if status_val == "conflict":
            code = 409
        elif status_val == "error":
            code = 503
        else:
            code = 404
        raise HTTPException(status_code=code, detail=result.get("reason") or "任务不存在")
    return result
