"""
测试 ErrorHandler — 验证可独立实例化、无单例
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from magnet_harvester.errors import (
    ErrorHandler,
    ErrorCategory,
    ErrorSeverity,
)


def test_independent_instances():
    """两个 ErrorHandler 实例互不干扰"""
    h1 = ErrorHandler()
    h2 = ErrorHandler()

    h1.record(ErrorCategory.CRAWLER, ErrorSeverity.ERROR, "error from h1")
    assert len(h1.get_recent_errors()) == 1
    assert len(h2.get_recent_errors()) == 0, "h2 不应受 h1 影响"


def test_no_singleton():
    """ErrorHandler() 每次都创建新实例"""
    h1 = ErrorHandler()
    h2 = ErrorHandler()
    assert h1 is not h2, "应创建不同实例"


def test_error_dedup():
    """相同 category+message 合并为一条记录"""
    h = ErrorHandler()
    h.record(ErrorCategory.CRAWLER, ErrorSeverity.ERROR, "same error")
    h.record(ErrorCategory.CRAWLER, ErrorSeverity.ERROR, "same error")
    assert len(h.get_recent_errors()) == 1
    assert h.get_recent_errors()[0].count == 2


def test_error_stats():
    """get_error_stats 返回正确的统计"""
    h = ErrorHandler()
    h.record(ErrorCategory.CRAWLER, ErrorSeverity.ERROR, "crawl error")
    h.record(ErrorCategory.CLASSIFIER, ErrorSeverity.WARNING, "classify warn")
    stats = h.get_error_stats()
    assert stats["total_errors"] == 2
    assert stats["unique_errors"] == 2


def test_cleanup_removes_only_entries_over_limit():
    """超过上限时只清理超出的旧记录，不额外丢 100 条。"""
    h = ErrorHandler()
    h._max_errors = 3

    for idx in range(4):
        h.record(ErrorCategory.CRAWLER, ErrorSeverity.WARNING, f"error {idx}")

    errors = h.get_recent_errors(limit=10)
    assert len(errors) == 3
    assert {e.message for e in errors} == {"error 1", "error 2", "error 3"}


def test_error_handler_redacts_secrets_on_record_and_emit():
    """BE-6: ErrorHandler 记录和 emit 的消息/details/traceback 均脱敏，/api/errors 不泄密。"""
    import logging

    h = ErrorHandler()
    h.record(
        ErrorCategory.NETWORK,
        ErrorSeverity.ERROR,
        "rpc failed Authorization: Bearer super_secret_999 token:aria2_sec",
        details={"header": "X-API-Key: key_abc_123", "nested": ["api_key=leak_me&x=1"]},
    )
    logger = logging.getLogger("magnet_harvester.aria2_client.test_redact")
    rec = logger.makeRecord(
        logger.name,
        logging.WARNING,
        __file__,
        1,
        "bad header Authorization: Basic dXNlcjpwYXNz",
        (),
        None,
    )
    h.emit(rec)

    errors = h.get_recent_errors(limit=10)
    dumped = str([e.to_dict() for e in errors])
    assert "super_secret_999" not in dumped
    assert "aria2_sec" not in dumped
    assert "key_abc_123" not in dumped
    assert "leak_me" not in dumped
    assert "dXNlcjpwYXNz" not in dumped
    assert "Bearer ***" in dumped
    assert "Basic ***" in dumped


if __name__ == "__main__":
    test_independent_instances()
    test_no_singleton()
    test_error_dedup()
    test_error_stats()
    test_cleanup_removes_only_entries_over_limit()
    print("=== ErrorHandler tests passed! ===")
