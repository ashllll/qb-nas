"""
REST routes backed by AppContext dependency injection.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from magnet_harvester.services.trackers import TrackerService

from magnet_harvester.config import read_secret, settings
from magnet_harvester.context.app_context import (
    AppContext,
    ItemQueryLike,
    ObservabilityLike,
    QBitRuntimeLike,
    UserActionExecutorLike,
    get_context,
)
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
from magnet_harvester.utils.auth import require_api_key, resolve_auth
from magnet_harvester.utils.infohash import normalize_infohash

log = logging.getLogger(__name__)

VALID_CATEGORIES = {"电影", "电视剧", "动漫", "音乐", "游戏", "软件", "综艺", "纪录片", "其他"}

router = APIRouter()


def _actions(ctx: AppContext) -> UserActionExecutorLike:
    if ctx.app_services.action_executor is None:
        raise HTTPException(status_code=500, detail="Action executor not configured")
    return ctx.app_services.action_executor


def _qbit_runtime(ctx: AppContext) -> QBitRuntimeLike:
    if ctx.runtime.qbit_runtime is None:
        raise HTTPException(status_code=500, detail="下载中心桥接尚未配置")
    return ctx.runtime.qbit_runtime


def _observability(ctx: AppContext) -> ObservabilityLike:
    if ctx.app_services.observability is None:
        raise HTTPException(status_code=500, detail="Observability snapshot not configured")
    return ctx.app_services.observability


def _item_queries(ctx: AppContext) -> ItemQueryLike:
    if ctx.app_services.item_queries is None:
        raise HTTPException(status_code=500, detail="Item queries not configured")
    return ctx.app_services.item_queries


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
    return await _observability(ctx).system_status()


@router.get("/api/stats")
async def get_stats(ctx: AppContext = Depends(get_context)):
    return await _observability(ctx).api_stats()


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
    if not status:
        status = "all"
    if not category or category == "all":
        category = None
    if not status_bucket or status_bucket == "all":
        status_bucket = None
    if status != "all":
        try:
            TaskStatus(status)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid status: {status}. Valid values: {[v.value for v in TaskStatus]}",
            )
    valid_buckets = set(STATUS_BUCKET_STATUSES) | {"unknown"}
    if status_bucket is not None and status_bucket not in valid_buckets:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status_bucket: {status_bucket}. Valid values: {sorted(valid_buckets)}",
        )
    if category is not None and category not in VALID_CATEGORIES:
        # StudioRule 会产生开放分类（厂牌名，如 SexArt）；库里真实存在的分类也要能筛，
        # 但排除 stats() 为 category=None 合成的 "未分类" 展示键（与 GET /api/categories 一致）。
        in_use = {
            name for name in (await ctx.core.store.stats()).by_category if name and name != "未分类"
        }
        if category not in in_use:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid category: {category}. Valid values: {sorted(VALID_CATEGORIES)}",
            )
    try:
        result = await _item_queries(ctx).page_items(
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
    result = await _item_queries(ctx).search_items(query=q, limit=limit)
    if ctx.runtime.stats is not None:
        ctx.runtime.stats.record_api_call()
    return result


@router.post("/api/crawl")
async def start_crawl(
    req: CrawlRequest, _=Depends(require_api_key), ctx: AppContext = Depends(get_context)
):
    """页面上的「采集」入口。

    配了采集服务时，网址走和 Mac 上报同一条路径（建任务、边抓边入库、结果与原因可查），
    避免页面和 Mac 两条链路行为分叉；没配（老装配/测试）时退回原有 pipeline 路径。

    采集服务这条链路只入库、不下载，所以 auto_download=true 直接 422：
    返回 200 却什么都不下载，调用方会一直等一个不会发生的下载。
    """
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
        outcome = await ingest.ingest_url(
            req.url,
            source="ui",
            depth=req.depth,
        )
        if not outcome.get("ok"):
            # 排不进后台是服务侧暂时问题（503）；网址/参数不可用才是 422。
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
    try:
        result = await _actions(ctx).start_crawl(
            req.url, depth=req.depth, auto_download=req.auto_download
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("start_crawl 异常: %s", exc)
        raise HTTPException(status_code=503, detail="服务暂时不可用")
    if not isinstance(result, dict):
        log.error("start_crawl 返回类型异常: %s, 值: %s", type(result), result)
        raise HTTPException(status_code=503, detail="服务内部错误")
    if result.get("status") == "error":
        raise HTTPException(status_code=503, detail=result.get("reason", "action failed"))
    return result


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
    try:
        if req.filter is not None:
            result = await _actions(ctx).download_filtered(req.filter)
        else:
            result = await _actions(ctx).download(req.hashes or [])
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
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("download_selected 异常: %s", exc)
        raise HTTPException(status_code=503, detail="服务暂时不可用")
    if not isinstance(result, dict):
        raise HTTPException(status_code=503, detail="服务内部错误")
    if result.get("status") == "error":
        raise HTTPException(status_code=503, detail=result.get("reason", "action failed"))
    return result


@router.post("/api/reclassify")
async def reclassify(
    req: ReclassifyRequest, ctx: AppContext = Depends(get_context), _=Depends(require_api_key)
):
    try:
        if req.filter is not None:
            result = await _actions(ctx).reclassify_filtered(req.filter)
        else:
            result = await _actions(ctx).reclassify(req.hashes or [])
    except HTTPException:
        raise
    except Exception as exc:
        log.exception("reclassify 异常: %s", exc)
        raise HTTPException(status_code=503, detail="服务暂时不可用")
    if not isinstance(result, dict):
        log.error("reclassify 返回类型异常: %s, 类型: %s", result, type(result))
        raise HTTPException(status_code=503, detail="服务内部错误")
    if result.get("status") == "error":
        raise HTTPException(status_code=503, detail=result.get("reason") or "action failed")
    return result


@router.get("/api/errors")
async def get_errors(
    category: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    if not category:
        category = None
    if not severity:
        severity = None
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
    return await _observability(ctx).health()


@router.get("/api/config")
async def get_config(_=Depends(require_api_key)):
    """读取下载中心桥接配置：读写都过同一份授权（trusted 局域网免 key，strict 要 key）。

    浏览器不保存 key，也要看见真实的地址，否则页面只能显示占位符。
    密钥绝不回显，只回答是否已配置；strict 下没 key 时页面按「只读」提示。
    """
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
    try:
        return await _qbit_runtime(ctx).replace_aria2_config(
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
        # 连接失败：原因留在 detail 里，hint 指向用户真正能改的东西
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
        # 根因（如 Permission denied '/app/.env.tmp'）必须原样给出来，
        # 否则用户只看到"持久化失败"却不知道是权限/挂载问题。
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
    """公开接口：回答这一页现在能不能写，不含任何凭据。

    N23 之后页面不再持钥匙，所以这里回答的是「访问模式 + 这份请求的写权限」：

    * ``trusted`` 模式（默认）：局域网内打开就是 ``write:true``，页面无横幅、
      按钮可用、WS 直连；带不带 key 都不影响。
    * ``strict`` 模式（未来外网/测试）：``required:true``、``write:false``，
      页面进入只读并给人话提示；程序用 ``X-API-Key`` 仍可写。
    * Host/Origin 不可信时：``write:false`` + ``reason`` 说明原因（防 rebinding）。

    判定与写接口共用 ``utils/auth.resolve_auth``，不在这里另算一套。
    """
    return resolve_auth(request).as_auth_payload()


@router.delete("/api/items")
async def clear_items(
    scope: str = Query(
        "",
        description="危险操作必须显式声明作用域；清空整个资源库用 scope=all",
    ),
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    """清空资源库。

    缺陷 ⑥：不带参数就清空全部，一次误触（脚本、curl、UI 双击）就可能清库。
    现在必须显式写 ``?scope=all``，否则 400 且不执行任何删除。
    """
    if scope != "all":
        raise HTTPException(
            status_code=400,
            detail={
                "detail": "DELETE /api/items 需要显式声明作用域，本次没有删除任何记录",
                "code": "delete_scope_required",
                "hint": "清空整个资源库请用 DELETE /api/items?scope=all；界面上的「清空」会自动带上这个参数。",
            },
        )
    try:
        result = await _actions(ctx).clear_items()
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
    """删除单条资源记录（只删资源库这一行，不动下载器里的任务）。

    用途：验收/清理测试条目，以及用户删掉一条不想留的记录。整库清空仍走
    ``DELETE /api/items?scope=all``（必须显式声明）。下载队列请在 NAS 下载中心操作。
    """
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
    try:
        removed = await _actions(ctx).remove_item(normalized)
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
    return {"status": "removed", "hash": normalized}


@router.post("/api/items/{hash_key}/unlock-pending")
async def unlock_pending_item(
    hash_key: str,
    ctx: AppContext = Depends(get_context),
    _=Depends(require_api_key),
):
    """显式人工确认解锁：仅清理 gid=NULL 的未决提交占位行，防止僵尸锁死且绝不自动盲目重发。"""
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
    unlocked = await unlock(normalized)
    return {"status": "unlocked" if unlocked else "not_pending", "hash": normalized}


@router.get("/api/categories")
async def get_categories(ctx: AppContext = Depends(get_context)):
    """固定分类 + 库里实际出现的分类（厂牌等开放分类）。"""
    try:
        in_use = (await ctx.core.store.stats()).by_category
    except Exception:
        in_use = {}
    extra = {name for name in in_use if name and name != "未分类"}
    return {"categories": sorted(VALID_CATEGORIES | extra)}


class TrackerUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


def _trackers(ctx: AppContext) -> TrackerService:
    if ctx.app_services.trackers is None:
        raise HTTPException(status_code=503, detail="Tracker 服务尚未启动")
    return ctx.app_services.trackers


@router.get("/api/trackers")
async def get_trackers(ctx: AppContext = Depends(get_context)):
    return _trackers(ctx).status()


@router.put("/api/trackers")
async def update_trackers(
    data: TrackerUpdate, ctx: AppContext = Depends(get_context), _=Depends(require_api_key)
):
    try:
        return await _trackers(ctx).set_enabled(data.enabled)
    except OSError as exc:
        log.exception("Tracker 设置持久化失败")
        raise HTTPException(status_code=500, detail="Tracker 设置保存失败") from exc


@router.post("/api/trackers/refresh")
async def refresh_trackers(ctx: AppContext = Depends(get_context), _=Depends(require_api_key)):
    return await _trackers(ctx).refresh()
