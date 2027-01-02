"""
REST routes backed by AppContext dependency injection.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Optional, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from magnet_harvester.config import read_secret, settings
from magnet_harvester.context.app_context import AppContext, get_context
from magnet_harvester.errors import ErrorCategory, ErrorSeverity
from magnet_harvester.models import (
    STATUS_BUCKET_STATUSES,
    Aria2ConfigUpdate,
    CrawlRequest,
    DownloadRequest,
    ReclassifyRequest,
    TaskStatus,
)
from magnet_harvester.services.user_actions import BatchLimitExceededError
from magnet_harvester.utils.auth import (
    check_auth_fail_rate_limit,
    is_auth_rate_limited,
    require_api_key,
    resolve_auth,
)
from magnet_harvester.utils.infohash import normalize_infohash

log = logging.getLogger(__name__)

VALID_CATEGORIES = {"电影", "电视剧", "动漫", "音乐", "游戏", "软件", "综艺", "纪录片", "其他"}
_VALID_BUCKETS = frozenset(STATUS_BUCKET_STATUSES) | {"unknown"}

router = APIRouter()
_T = TypeVar("_T")


def _require_svc(obj: _T | None, detail: str, *, status_code: int = 500) -> _T:
    if obj is None:
        raise HTTPException(status_code=status_code, detail=detail)
    return obj


async def _run_action(name: str, fn: Callable[[], Awaitable[dict]]) -> dict:
    """统一执行动作并返回字典校验，消除 start_crawl/download/reclassify 重复异常样板。"""
    try:
        result = await fn()
    except HTTPException:
        raise
    except BatchLimitExceededError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "detail": str(exc),
                "code": "batch_limit_exceeded",
                "matched_count": exc.matched_count,
                "max_batch": exc.max_batch,
                "hint": "请先通过分类、状态或关键词缩小筛选范围，再分批提交下载。",
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        log.exception("%s 异常: %s", name, exc)
        raise HTTPException(status_code=503, detail="服务暂时不可用")
    if not isinstance(result, dict):
        log.error("%s 返回类型异常: %s", name, type(result))
        raise HTTPException(status_code=503, detail="服务内部错误")
    if result.get("status") == "error":
        raise HTTPException(status_code=503, detail=result.get("reason") or "action failed")
    return result


async def _task_snapshot(ctx: AppContext, task_id: str) -> dict:
    task_manager = ctx.runtime.bg_manager
    get_task = getattr(task_manager, "get_task", None)
    if callable(get_task):
        snapshot = get_task(task_id)
        if snapshot is not None:
            return snapshot
    ingest = getattr(ctx.app_services, "ingest", None)
    get_job = getattr(ingest, "get_job", None)
    if callable(get_job):
        job = await get_job(task_id)
        if job is not None:
            return {**job, "task_id": job.get("job_id") or task_id}
    if not callable(get_task):
        raise HTTPException(status_code=500, detail="Background task manager not configured")
    raise HTTPException(status_code=404, detail="Task not found")


def _classifier_reload(ctx: AppContext) -> dict:
    reload_rules = getattr(ctx.core.classifier, "reload_rules", None)
    if reload_rules is None:
        raise HTTPException(status_code=500, detail="Classifier reload not configured")
    return reload_rules()


@router.get("/api/status")
async def system_status(ctx: AppContext = Depends(get_context)):
    return await _require_svc(
        ctx.app_services.observability, "Observability snapshot not configured"
    ).system_status()


@router.get("/api/stats")
async def get_stats(ctx: AppContext = Depends(get_context)):
    return await _require_svc(
        ctx.app_services.observability, "Observability snapshot not configured"
    ).api_stats()


@router.get("/api/items")
async def get_items(
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    status_bucket: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=200),
    cursor: Optional[str] = Query(None, max_length=1024),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    order: str = Query("name", pattern="^(name|newest)$"),
    ctx: AppContext = Depends(get_context),
):
    status = status or "all"
    category = None if (not category or category == "all") else category
    status_bucket = None if (not status_bucket or status_bucket == "all") else status_bucket
    if status != "all":
        try:
            TaskStatus(status)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid status: {status}. Valid values: {[v.value for v in TaskStatus]}",
            )
    if status_bucket is not None and status_bucket not in _VALID_BUCKETS:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status_bucket: {status_bucket}. Valid values: {sorted(_VALID_BUCKETS)}",
        )
    if category is not None and category not in VALID_CATEGORIES:
        if (
            category == "未分类"
            or len(category) > 128
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in category)
        ):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid category: {category}. Valid values: {sorted(VALID_CATEGORIES)}",
            )
    try:
        result = await _require_svc(
            ctx.app_services.item_queries, "Item queries not configured"
        ).page_items(
            category=category,
            status=status,
            status_bucket=status_bucket,
            q=q,
            limit=limit,
            offset=offset,
            order=order,
            cursor=cursor,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "detail": str(exc),
                "code": "invalid_cursor",
                "hint": "分页游标已失效或排序方式变更，请回到第 1 页重新翻页。",
            },
        ) from exc
    if ctx.runtime.stats is not None:
        ctx.runtime.stats.record_api_call()
    return result


@router.get("/api/items/search")
async def search_items(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(20, ge=1, le=100),
    ctx: AppContext = Depends(get_context),
):
    result = await _require_svc(
        ctx.app_services.item_queries, "Item queries not configured"
    ).search_items(query=q, limit=limit)
    if ctx.runtime.stats is not None:
        ctx.runtime.stats.record_api_call()
    return result


@router.post("/api/crawl")
async def start_crawl(
    req: CrawlRequest, _=Depends(require_api_key), ctx: AppContext = Depends(get_context)
):
    """页面上的「采集」入口：走 IngestService 统一任务队列，只入库不自动下载。"""
    ingest = getattr(ctx.app_services, "ingest", None)
    if ingest is not None:
        if req.auto_download:
            raise HTTPException(
                status_code=422,
                detail={
                    "detail": "这条采集入口不自动下载，只把抓到的条目入库。",
                    "code": "auto_download_not_supported",
                    "hint": "去掉 auto_download；采集完成后用 POST /api/download（带 infohash）提交下载。",
                },
            )
        outcome = await ingest.ingest_url(req.url, source="ui", depth=req.depth)
        if not outcome.get("ok"):
            code = 503 if outcome.get("status") == "error" else 422
            raise HTTPException(status_code=code, detail=outcome.get("reason") or "网址不可用")
        if outcome.get("item_id"):
            return outcome
        if ctx.runtime.stats is not None:
            ctx.runtime.stats.record_crawl()
        return {
            "status": "started",
            "url": req.url,
            "depth": req.depth,
            "job_id": outcome.get("job_id"),
            "task_id": outcome.get("job_id"),
            "reason": outcome.get("reason") or "",
        }
    actions = _require_svc(ctx.app_services.action_executor, "Action executor not configured")
    return await _run_action(
        "start_crawl",
        lambda: actions.start_crawl(req.url, depth=req.depth, auto_download=req.auto_download),
    )


@router.get("/api/tasks/{task_id}")
async def get_task_status(
    task_id: str,
    _=Depends(require_api_key),
    ctx: AppContext = Depends(get_context),
):
    return await _task_snapshot(ctx, task_id)


@router.post("/api/classifier/reload")
async def reload_classifier(
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    return await asyncio.to_thread(_classifier_reload, ctx)


@router.post("/api/download")
async def download_selected(
    req: DownloadRequest, ctx: AppContext = Depends(get_context), _=Depends(require_api_key)
):
    actions = _require_svc(ctx.app_services.action_executor, "Action executor not configured")
    return await _run_action(
        "download_selected",
        lambda: (
            actions.download_filtered(req.filter)
            if req.filter is not None
            else actions.download(req.hashes or [])
        ),
    )


@router.post("/api/reclassify")
async def reclassify(
    req: ReclassifyRequest, ctx: AppContext = Depends(get_context), _=Depends(require_api_key)
):
    actions = _require_svc(ctx.app_services.action_executor, "Action executor not configured")
    return await _run_action(
        "reclassify",
        lambda: (
            actions.reclassify_filtered(req.filter)
            if req.filter is not None
            else actions.reclassify(req.hashes or [])
        ),
    )


@router.get("/api/errors")
async def get_errors(
    category: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    try:
        cat = ErrorCategory(category) if category else None
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid error category: {category}")
    try:
        sev = ErrorSeverity(severity) if severity else None
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Invalid error severity: {severity}")
    eh = ctx.runtime.error_handler
    if eh is None:
        return {"errors": [], "stats": {}}
    errors = eh.get_recent_errors(cat, sev, limit)
    if ctx.runtime.stats is not None:
        ctx.runtime.stats.record_api_call()
    return {"errors": [e.to_dict() for e in errors], "stats": eh.get_error_stats()}


@router.post("/api/errors/clear")
async def clear_resolved_errors(ctx: AppContext = Depends(get_context), _=Depends(require_api_key)):
    if ctx.runtime.error_handler is not None:
        ctx.runtime.error_handler.clear_all()
    return {"status": "cleared", "message": "已清除所有错误"}


@router.get("/api/health")
async def health_check(ctx: AppContext = Depends(get_context)):
    return await _require_svc(
        ctx.app_services.observability, "Observability snapshot not configured"
    ).health()


@router.get("/api/config")
async def get_config(_=Depends(require_api_key)):
    return {
        "aria2_rpc_url": settings.ARIA2_RPC_URL,
        "aria2_save_path": settings.ARIA2_SAVE_PATH,
        "aria2_secret_configured": bool(read_secret(settings.ARIA2_SECRET).strip()),
    }


@router.put("/api/config")
async def update_config(
    data: Aria2ConfigUpdate,
    _=Depends(require_api_key),
    ctx: AppContext = Depends(get_context),
):
    qbit_rt = _require_svc(ctx.runtime.qbit_runtime, "下载中心桥接尚未配置")
    try:
        return await qbit_rt.replace_aria2_config(
            rpc_url=data.aria2_rpc_url,
            secret=data.aria2_secret,
            save_path=data.aria2_save_path,
        )
    except ValueError as exc:
        log.error("配置验证失败: %s", exc)
        raise HTTPException(
            status_code=422,
            detail={
                "detail": f"下载中心桥接配置不合法：{exc}",
                "code": "invalid_config",
                "hint": "地址填写 http(s)://NAS:6800/jsonrpc；使用桥接 RPC 密钥，目录留空使用桥接默认目录。",
            },
        ) from exc
    except RuntimeError as exc:
        log.error("下载中心桥接连接失败: %s", exc)
        raise HTTPException(
            status_code=503,
            detail={
                "detail": f"连不上下载中心桥接：{exc}",
                "code": "aria2_connect_failed",
                "hint": "检查 aria2bridge 是否运行、RPC 地址和密钥是否正确，以及桥接的下载中心自检结果。",
            },
        ) from exc
    except OSError as exc:
        log.error("下载中心桥接配置持久化失败: %s", exc)
        raise HTTPException(
            status_code=500,
            detail={
                "detail": f"下载中心桥接配置写入失败：{exc}",
                "code": "config_persist_failed",
                "hint": "这次修改没有生效。NAS 上的配置目录不可写（权限或挂载问题），请让部署侧检查该目录的属主与权限后重试。",
            },
        ) from exc


@router.get("/api/auth")
async def auth_status(request: Request, ctx: AppContext = Depends(get_context)):
    auth = resolve_auth(request)
    supplied = (request.headers.get("x-api-key") or "").strip()
    if auth.required and not auth.trusted and supplied:
        if is_auth_rate_limited(request):
            raise HTTPException(
                status_code=429,
                detail={
                    "detail": "认证失败次数过多，请稍后重试",
                    "code": "auth_rate_limited",
                    "hint": "请检查客户端 X-API-Key 配置，1 分钟后自动解除限流。",
                },
            )
        if auth.key_state == "invalid" and not check_auth_fail_rate_limit(request):
            raise HTTPException(
                status_code=429,
                detail={
                    "detail": "认证失败次数过多，请稍后重试",
                    "code": "auth_rate_limited",
                    "hint": "请检查客户端 X-API-Key 配置，1 分钟后自动解除限流。",
                },
            )
    return auth.as_auth_payload()


@router.delete("/api/items")
async def clear_items(
    scope: str = Query("", description="危险操作必须显式声明作用域；清空整个资源库用 scope=all"),
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    if scope != "all":
        raise HTTPException(
            status_code=400,
            detail={
                "detail": "DELETE /api/items 需要显式声明作用域，本次没有删除任何记录",
                "code": "delete_scope_required",
                "hint": "清空整个资源库请用 DELETE /api/items?scope=all；界面上的「清空」会自动带上这个参数。",
            },
        )
    actions = _require_svc(ctx.app_services.action_executor, "Action executor not configured")
    try:
        result = await actions.clear_items()
        cleanup = getattr(ctx.core.qbit, "purge_terminal_bindings", None)
        if callable(cleanup):
            try:
                await cleanup()
            except Exception:
                log.debug("清理已结束 aria2_bindings 记录失败", exc_info=True)
        log.warning("资源库被清空（scope=all）：%s", result)
        return result
    except Exception as exc:
        error_id = uuid.uuid4().hex[:8]
        log.exception("清空 items 失败 error_id=%s", error_id)
        raise HTTPException(
            status_code=503,
            detail={
                "detail": f"清空资源库失败（错误号 {error_id}）",
                "code": "clear_items_failed",
                "hint": "资源库没有被清空。稍后重试；持续失败请查 NAS 日志。",
                "error_id": error_id,
            },
        ) from exc


@router.delete("/api/items/{hash_key}")
async def delete_item(
    hash_key: str,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    normalized = normalize_infohash(hash_key)
    if not normalized:
        raise HTTPException(
            status_code=400,
            detail={
                "detail": "hash 不是可识别的 infohash（40 位 hex 或 32 位 base32）",
                "code": "invalid_infohash",
                "hint": "从资源库复制 40 位 infohash 再试；清空整库请用 DELETE /api/items?scope=all。",
            },
        )
    actions = _require_svc(ctx.app_services.action_executor, "Action executor not configured")
    try:
        removed = await actions.remove_item(normalized)
    except Exception as exc:
        error_id = uuid.uuid4().hex[:8]
        log.exception("删除单条资源失败 hash=%s error_id=%s", normalized, error_id)
        raise HTTPException(
            status_code=503,
            detail={
                "detail": f"删除资源失败（错误号 {error_id}）",
                "code": "delete_item_failed",
                "hint": "这条记录没有被删除。稍后重试；持续失败请查 NAS 日志。",
                "error_id": error_id,
            },
        ) from exc
    if not removed:
        raise HTTPException(
            status_code=404,
            detail={
                "detail": "资源库里没有这个 infohash",
                "code": "item_not_found",
                "hint": "刷新列表确认它是否已被删除；删除下载任务请到 NAS 下载中心操作。",
            },
        )
    cleanup = getattr(ctx.core.qbit, "purge_terminal_bindings", None)
    if callable(cleanup):
        try:
            await cleanup(normalized)
        except Exception:
            log.debug("删除单条时清理终态 aria2_bindings 失败 hash=%s", normalized, exc_info=True)
    return {"status": "removed", "hash": normalized}


@router.post("/api/items/{hash_key}/unlock-pending")
async def unlock_pending_item(
    hash_key: str,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    normalized = normalize_infohash(hash_key)
    if not normalized:
        raise HTTPException(
            status_code=400,
            detail={
                "detail": "hash 不是可识别的 infohash（40 位 hex 或 32 位 base32）",
                "code": "invalid_infohash",
                "hint": "请传入 40 位十六进制或 32 位 Base32 infohash。",
            },
        )
    unlock = getattr(ctx.core.qbit, "unlock_pending_binding", None)
    if not callable(unlock):
        raise HTTPException(status_code=501, detail="当前下载器适配器不支持未决占位解锁")
    try:
        unlocked = await unlock(normalized)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "detail": f"下载中心桥接配置不合法：{exc}",
                "code": "invalid_config",
                "hint": "请先在连接设置中修正 Aria2 RPC 地址后再执行解锁。",
            },
        ) from exc
    return {"status": "unlocked" if unlocked else "not_pending", "hash": normalized}


@router.get("/api/categories")
async def get_categories(ctx: AppContext = Depends(get_context)):
    """固定分类 + 库里实际出现的分类（走索引去重，不再全表 GROUP BY stats()）。"""
    extra: set[str] = set()
    try:
        distinct = getattr(ctx.core.store, "distinct_categories", None)
        if callable(distinct):
            extra = {name for name in await distinct() if name and name != "未分类"}
        else:
            extra = {
                name
                for name in (await ctx.core.store.stats()).by_category
                if name and name != "未分类"
            }
    except Exception as exc:
        log.warning("获取动态分类失败，回退至静态分类列表: %s", exc)
    return {"categories": sorted(VALID_CATEGORIES | extra)}


class TrackerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


@router.get("/api/trackers")
async def get_trackers(ctx: AppContext = Depends(get_context)):
    return _require_svc(ctx.app_services.trackers, "Tracker 服务尚未启动", status_code=503).status()


@router.put("/api/trackers")
async def update_trackers(
    data: TrackerUpdate, ctx: AppContext = Depends(get_context), _=Depends(require_api_key)
):
    trackers = _require_svc(ctx.app_services.trackers, "Tracker 服务尚未启动", status_code=503)
    try:
        return await trackers.set_enabled(data.enabled)
    except OSError as exc:
        log.exception("Tracker 设置持久化失败")
        raise HTTPException(status_code=500, detail="Tracker 设置保存失败") from exc


@router.post("/api/trackers/refresh")
async def refresh_trackers(ctx: AppContext = Depends(get_context), _=Depends(require_api_key)):
    return await _require_svc(
        ctx.app_services.trackers, "Tracker 服务尚未启动", status_code=503
    ).refresh()
