from __future__ import annotations

import math
from datetime import datetime
from enum import Enum
from typing import Any, List, Literal, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from magnet_harvester.utils.timeutil import to_utc, utc_now
from magnet_harvester.utils.url_validator import URLValidationError, validate_crawl_url


class TaskStatus(str, Enum):
    pending = "pending"
    classifying = "classifying"
    adding = "adding"
    queued = "queued"
    downloading = "downloading"
    # 已加入 qB、处于停止/暂停（qB v5 的 stoppedDL、v4 的 pausedDL）。
    # 语义上属成功路径：种子在 qB 里，只是没在跑，不是失败。
    paused = "paused"
    success = "success"
    error = "error"
    skipped = "skipped"


# 下载中心同步只关心已提交到桥接的活跃条目。paused 必须在内：用户在下载中心里
# 恢复下载后，库里要从「已暂停」跟着变成下载中；error 也在内：下载中心侧状态可能被修好。
# store.SQLiteItemStore 用这个常量建同步部分索引，新增活跃状态时索引会跟着重建。
SYNC_ACTIVE_STATUSES = (
    TaskStatus.adding.value,
    TaskStatus.queued.value,
    TaskStatus.downloading.value,
    TaskStatus.paused.value,
    TaskStatus.error.value,
)

MAX_BATCH_DOWNLOAD = 500
MAX_BATCH_RECLASSIFY = 500

StatusBucket = Literal[
    "waiting",
    "active",
    "paused",
    "done",
    "failed",
    "skipped",
    "unknown",
]

STATUS_BUCKET_STATUSES: dict[str, tuple[str, ...]] = {
    "waiting": (TaskStatus.pending.value, TaskStatus.classifying.value),
    "active": (TaskStatus.adding.value, TaskStatus.queued.value, TaskStatus.downloading.value),
    "paused": (TaskStatus.paused.value,),
    "done": (TaskStatus.success.value,),
    "failed": (TaskStatus.error.value,),
    "skipped": (TaskStatus.skipped.value,),
}

STATUS_TO_BUCKET: dict[str, str] = {
    st: bucket for bucket, statuses in STATUS_BUCKET_STATUSES.items() for st in statuses
}


def bucket_counts_from_by_status(by_status: Mapping[str, int]) -> dict[str, int]:
    """按 UI 统计桶口径聚合全库状态计数。"""
    counts = {
        "all": 0,
        "waiting": 0,
        "active": 0,
        "paused": 0,
        "done": 0,
        "failed": 0,
        "skipped": 0,
        "unknown": 0,
    }
    for raw_status, raw_cnt in by_status.items():
        cnt = int(raw_cnt or 0)
        if cnt <= 0:
            continue
        counts["all"] += cnt
        bucket = STATUS_TO_BUCKET.get(str(raw_status), "unknown")
        counts[bucket] += cnt
    return counts


class MagnetItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    hash: str
    name: str
    magnet: str
    size: Optional[str] = None
    # 来源可追溯：source_url = 用户复制/提交的入口地址（根 URL、magnet://… 或手动输入），
    # detail_url = 真正出现该磁力的详情页（抓取时才有）。
    source_url: str = ""
    detail_url: Optional[str] = None
    # 批次：一次上报/一次抓取任务的标识，UI 用它显示「从 1 个网址收到 8 条」。
    batch_id: Optional[str] = None
    # 来源类型：mac_magnet / mac_url / ui_magnet / ui_url / crawl（历史条目为空）
    source_kind: str = ""
    category: Optional[str] = None
    save_path: Optional[str] = None
    status: TaskStatus = TaskStatus.pending
    progress: float = 0.0
    torrent_state: Optional[str] = None
    error_msg: Optional[str] = None
    # 乐观锁版本号与手动分类锁（防并发状态覆写与提交前自动分类覆盖用户手动分类）
    version: int = 0
    category_locked: bool = False
    # 带时区的 UTC（《约定》第 1 条）：naive 时间戳不许进库、不许进响应。
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("progress")
    @classmethod
    def clamp_progress(cls, v: float) -> float:
        """确保进度值在 0.0–100.0 范围内（含 NaN / ±inf 防护）。"""
        v = float(v)
        if not math.isfinite(v):
            return 0.0
        return max(0.0, min(v, 100.0))

    @field_validator("created_at", "updated_at")
    @classmethod
    def ensure_utc(cls, v: datetime) -> datetime:
        """naive 时间按 UTC 解释并补上时区，保证进库/进响应的时间戳都带 tzinfo。"""
        return to_utc(v)


class CrawlRequest(BaseModel):
    url: str
    depth: int = 1
    auto_download: bool = False

    # Fix C: clamp depth to prevent exponential page explosion
    @field_validator("depth")
    @classmethod
    def clamp_depth(cls, v: int) -> int:
        return max(1, min(v, 3))

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        try:
            validate_crawl_url(v)
        except URLValidationError as e:
            raise ValueError(str(e))
        return v


class ItemFilter(BaseModel):
    """服务端筛选条件（供批量下载/批量重分类复用，与 GET /api/items 语义对齐）。"""

    model_config = ConfigDict(extra="forbid")

    category: Optional[str] = Field(default=None, max_length=128)
    status_bucket: Optional[StatusBucket] = None
    q: Optional[str] = Field(default=None, max_length=200)

    @field_validator("category", mode="before")
    @classmethod
    def _normalize_category(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        text = str(v).strip()
        if not text or text == "all":
            return None
        return text

    @field_validator("status_bucket", mode="before")
    @classmethod
    def _normalize_status_bucket(cls, v: Any) -> Any:
        if v is None:
            return None
        text = str(v).strip()
        if not text or text == "all":
            return None
        return text

    @field_validator("q", mode="before")
    @classmethod
    def _normalize_q(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        text = str(v).strip()
        return text or None


class DownloadRequest(BaseModel):
    hashes: Optional[List[str]] = Field(default=None, min_length=1, max_length=MAX_BATCH_DOWNLOAD)
    filter: Optional[ItemFilter] = None

    @model_validator(mode="after")
    def _require_exactly_one_selector(self) -> DownloadRequest:
        if (self.hashes is None) == (self.filter is None):
            raise ValueError("hashes 与 filter 必须二选一且不能同时提供")
        return self


class ReclassifyRequest(BaseModel):
    hashes: Optional[List[str]] = Field(default=None, min_length=1, max_length=MAX_BATCH_RECLASSIFY)
    filter: Optional[ItemFilter] = None

    @model_validator(mode="after")
    def _require_exactly_one_selector(self) -> ReclassifyRequest:
        if (self.hashes is None) == (self.filter is None):
            raise ValueError("hashes 与 filter 必须二选一且不能同时提供")
        return self


# ── WebSocket 事件契约模型（P2-8） ──────────────────────


class IngestReceivedEvent(BaseModel):
    event_id: str
    kind: str
    status: str
    reason: str = ""
    item_id: Optional[str] = None
    job_id: Optional[str] = None
    device: str = ""
    created_at: str


class ItemsClearedEvent(BaseModel):
    count: int = Field(ge=0)


class ClassifyDoneEvent(BaseModel):
    hash: str
    category: str
    status: str
    confidence: str = ""
    reason: str = ""
    updated_at: str


class JobUpdatedEvent(BaseModel):
    job_id: str
    url: str = ""
    status: Literal["queued", "running", "done", "error"]
    found: int = 0
    added: int = 0
    duplicates: int = 0
    summary: str = ""
    elapsed_ms: Optional[float] = None
    errors: List[Any] = Field(default_factory=list)


WS_EVENT_MODELS: dict[str, type[BaseModel]] = {
    "ingest_received": IngestReceivedEvent,
    "items_cleared": ItemsClearedEvent,
    "classify_done": ClassifyDoneEvent,
    "job_updated": JobUpdatedEvent,
}


class Aria2ConfigUpdate(BaseModel):
    """桥接配置更新；省略密钥表示保留已配置的密钥。"""

    model_config = {"extra": "forbid"}
    aria2_rpc_url: Optional[str] = None
    aria2_secret: Optional[str] = Field(default=None, repr=False)
    aria2_save_path: Optional[str] = None


# ── Mac → NAS 入库（采集中心入口） ──────────────────────


class IngestKind(str, Enum):
    """上报类型：磁力链接或网页地址。"""

    magnet = "magnet"
    url = "url"
    torrent_url = "torrent_url"


class IngestRequest(BaseModel):
    """Mac 代理上报的一条事件。

    幂等键是 ``event_id``（客户端生成，重发返回 duplicate）；磁力另按归一化
    infohash 去重，所以同一条磁力用不同 event_id 重发也不会重复入库。
    """

    event_id: Optional[str] = Field(default=None, max_length=128)
    kind: IngestKind
    value: str = Field(min_length=1, max_length=8192)
    captured_at: Optional[datetime] = None
    device: Optional[str] = Field(default=None, max_length=64)

    @field_validator("value")
    @classmethod
    def strip_value(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("value 不能为空")
        return v

    @field_validator("event_id")
    @classmethod
    def strip_event_id(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None
