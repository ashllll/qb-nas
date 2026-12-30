"""统一错误处理模块（P3-1）：作为标准 logging.Handler 挂载，防递归且深拷贝防竞态。"""

from __future__ import annotations

import copy
import hashlib
import logging
import re
import threading
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import List, Optional

from magnet_harvester.logger import redact_secrets
from magnet_harvester.utils.timeutil import utc_now

log = logging.getLogger(__name__)


class ErrorSeverity(str, Enum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class ErrorCategory(str, Enum):
    NETWORK = "network"
    CRAWLER = "crawler"
    CLASSIFIER = "classifier"
    STORAGE = "storage"
    CONFIG = "config"
    UNKNOWN = "unknown"


@dataclass
class ErrorRecord:
    error_id: str
    category: ErrorCategory
    severity: ErrorSeverity
    message: str
    details: dict[str, object]
    timestamp: datetime = field(default_factory=utc_now)
    traceback: Optional[str] = None
    count: int = 1
    resolved: bool = False

    def to_dict(self) -> dict:
        return {
            "error_id": self.error_id,
            "category": self.category.value,
            "severity": self.severity.value,
            "message": self.message,
            "details": copy.deepcopy(self.details),
            "timestamp": self.timestamp.isoformat(),
            "count": self.count,
            "resolved": self.resolved,
        }


def _category_from_logger_name(name: str) -> ErrorCategory:
    low = (name or "").lower().removeprefix("magnet_harvester.")
    if any(
        k in low
        for k in (
            "crawl",
            "page_fetch",
            "site_walker",
            "dynamic_page",
            "magnet_parser",
            "magnet_sources",
        )
    ):
        return ErrorCategory.CRAWLER
    if "classifier" in low:
        return ErrorCategory.CLASSIFIER
    if any(k in low for k in ("store", "jobs", "db")):
        return ErrorCategory.STORAGE
    if "config" in low:
        return ErrorCategory.CONFIG
    if any(k in low for k in ("aria2", "qbit", "http", "tracker", "websocket", "sync")):
        return ErrorCategory.NETWORK
    return ErrorCategory.UNKNOWN


def _severity_from_levelno(levelno: int) -> ErrorSeverity:
    if levelno >= logging.CRITICAL:
        return ErrorSeverity.CRITICAL
    if levelno >= logging.ERROR:
        return ErrorSeverity.ERROR
    if levelno >= logging.WARNING:
        return ErrorSeverity.WARNING
    if levelno >= logging.INFO:
        return ErrorSeverity.INFO
    return ErrorSeverity.DEBUG


def _format_exception_tb(exc: BaseException | None) -> Optional[str]:
    if exc is None:
        return None
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    return formatted or None


_SENSITIVE_DICT_KEY_RE = re.compile(
    r"(?:^|[-_.]|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z]))"
    r"(?i:api[-_]?key|secret|password|passwd|pwd|token|authorization|cookie|cookies|set[-_]?cookie)"
    r"(?:$|[-_.]|(?=[A-Z]))"
)
_NON_SECRET_METRIC_SUFFIX_RE = re.compile(
    r"(?:[-_.]|(?<=[a-z0-9])(?=[A-Z]))"
    r"(?i:count|total|len|length|size|limit|max|min|ttl|timeout|ms|sec|seconds)$"
)


def _is_sensitive_dict_key(key: str) -> bool:
    stripped = key.strip()
    if not _SENSITIVE_DICT_KEY_RE.search(stripped):
        return False
    return not _NON_SECRET_METRIC_SUFFIX_RE.search(stripped)


def _redact_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        redacted_dict: dict[object, object] = {}
        for k, v in value.items():
            safe_k = redact_secrets(k) if isinstance(k, str) else _redact_value(k)
            if _is_sensitive_dict_key(str(k)):
                redacted_dict[safe_k] = "" if v == "" or v is None else "***"
            else:
                redacted_dict[safe_k] = _redact_value(v)
        return redacted_dict
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, set):
        return {_redact_value(item) for item in value}
    return redact_secrets(str(value))


class ErrorHandler(logging.Handler):
    """结构化错误收集器（标准 logging.Handler 子类，默认只收集 WARNING 及以上日志）。

    ``__init__`` 不自动挂载到根 logger，避免单测实例间互相串扰；
    应用运行期由 ``AppRuntime.start()`` 挂载、``AppRuntime.stop()`` 显式卸载。
    """

    def __init__(self, level: int = logging.WARNING):
        super().__init__(level=level)
        self._errors: dict[str, ErrorRecord] = {}
        self._max_errors = 1000
        self._lock = threading.Lock()

    def _generate_error_id(
        self, category: ErrorCategory, message: str, details: dict[str, object] | None = None
    ) -> str:
        key = f"{category.value}:{message}"
        if details:
            detail_parts = sorted(f"{k}={v!r}" for k, v in details.items())
            key += ":" + ":".join(detail_parts)
        return hashlib.sha256(key.encode()).hexdigest()[:12]

    def _store(
        self,
        category: ErrorCategory,
        severity: ErrorSeverity,
        message: str,
        details: dict[str, object] | None = None,
        tb_text: Optional[str] = None,
    ) -> ErrorRecord:
        safe_message = redact_secrets(message)
        safe_tb = redact_secrets(tb_text) if tb_text else None
        copied_details = _redact_value(copy.deepcopy(details)) if details else {}
        assert isinstance(copied_details, dict)
        error_id = self._generate_error_id(category, safe_message, copied_details)
        with self._lock:
            if error_id in self._errors:
                record = self._errors[error_id]
                record.count += 1
                record.details.update(copied_details)
                record.timestamp = utc_now()
                # BUG-26: 只在第一次出现时记录 traceback，重复时不覆盖
                if safe_tb and record.traceback is None:
                    record.traceback = safe_tb
            else:
                record = ErrorRecord(
                    error_id=error_id,
                    category=category,
                    severity=severity,
                    message=safe_message,
                    details=copied_details,
                    traceback=safe_tb,
                )
                self._errors[error_id] = record

                if len(self._errors) > self._max_errors:
                    self._cleanup_old_errors()
            return copy.deepcopy(record)

    def record(
        self,
        category: ErrorCategory,
        severity: ErrorSeverity,
        message: str,
        details: dict[str, object] | None = None,
        exc: Optional[Exception] = None,
    ) -> str:
        tb_text = _format_exception_tb(exc)
        stored = self._store(category, severity, message, details, tb_text)

        # 附带 _error_handler_internal 防重入标记，杜绝挂载到 logger 后无限递归与双计
        internal_extra = {"details": stored.details, "_error_handler_internal": True}
        if severity == ErrorSeverity.ERROR:
            log.error("Error [%s]: %s", stored.error_id, stored.message, extra=internal_extra)
        elif severity == ErrorSeverity.CRITICAL:
            log.critical(
                "Critical error [%s]: %s", stored.error_id, stored.message, extra=internal_extra
            )

        return stored.error_id

    def emit(self, record: logging.LogRecord) -> None:
        """标准 logging.Handler 入口：过滤自身内部日志防递归，收口 WARNING+ 日志到内存错误表。"""
        if getattr(record, "_error_handler_internal", False) or record.name == __name__:
            return
        try:
            message = record.getMessage()
            category = _category_from_logger_name(record.name)
            severity = _severity_from_levelno(record.levelno)
            tb_text: Optional[str] = None
            if record.exc_info and record.exc_info[1] is not None:
                tb_text = "".join(traceback.format_exception(*record.exc_info)).strip() or None
            details: dict[str, object] = {"logger": record.name}
            extra_details = getattr(record, "details", None)
            if isinstance(extra_details, dict):
                details.update(extra_details)
            self._store(category, severity, message, details, tb_text)
        except Exception:
            self.handleError(record)

    def _cleanup_old_errors(self):
        """调用方必须已持有 self._lock"""
        while len(self._errors) > self._max_errors:
            oldest_id = min(self._errors, key=lambda eid: self._errors[eid].timestamp)
            del self._errors[oldest_id]

    def get_recent_errors(
        self,
        category: Optional[ErrorCategory] = None,
        severity: Optional[ErrorSeverity] = None,
        limit: int = 50,
    ) -> List[ErrorRecord]:
        with self._lock:
            errors = [copy.deepcopy(e) for e in self._errors.values()]
        if category:
            errors = [e for e in errors if e.category == category]
        if severity:
            errors = [e for e in errors if e.severity == severity]
        errors.sort(key=lambda x: x.timestamp, reverse=True)
        return errors[:limit]

    def get_error_stats(self) -> dict:
        with self._lock:
            records = list(self._errors.values())
        by_category: dict[str, int] = {}
        by_severity: dict[str, int] = {}
        for record in records:
            cat = record.category.value
            sev = record.severity.value
            by_category[cat] = by_category.get(cat, 0) + record.count
            by_severity[sev] = by_severity.get(sev, 0) + record.count
        return {
            "total_errors": sum(r.count for r in records),
            "unique_errors": len(records),
            "by_category": by_category,
            "by_severity": by_severity,
        }

    def clear_all(self):
        with self._lock:
            count = len(self._errors)
            self._errors.clear()
        log.info("已清理 %d 个错误记录", count, extra={"_error_handler_internal": True})
