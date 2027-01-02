"""
Logging configuration for Magnet Harvester.

Provides a single configure_logging() entry point with universal case-insensitive
credential redaction across console, file, and uvicorn handlers.
"""

from __future__ import annotations

import copy
import logging
import logging.handlers
import re
import sys
from pathlib import Path

from uvicorn.logging import AccessFormatter, DefaultFormatter

# ── 统一大小写不敏感凭据脱敏 ─────────────────────────

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # URL 内嵌凭据：http(s) / socks5(h) / ws(s)://user:pass@host
    (
        re.compile(
            r"((?:https?|socks5h?|wss?)://[^/\s:@\"']+:)(?!\*\*\*@)[^@\s/\"']+(@)",
            re.IGNORECASE,
        ),
        r"\1***\2",
    ),
    # 查询串、JSON 或 Python dict 形式：api_key=... / "api_key": "..." / 'aria2_secret': '...'
    (
        re.compile(
            r"([\"']?(?:api_key|aria2_secret)[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^&\s,;\}\]]*)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    # 请求头、JSON 或 Python dict 形式：X-API-Key: ... / 'X-API-Key': '...'
    (
        re.compile(
            r"([\"']?x-api-key[\"']?\s*[:=]\s*)(?:\"[^\"]+\"|'[^']+'|[^\s,;\"'\}\]]+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    # Authorization: Bearer ... / Basic ... / "Bearer ..." / {'Authorization': 'Bearer ...'}
    (
        re.compile(
            r"([\"']?authorization[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|basic|token|digest)\s+)?)"
            r"(?:\"[^\"]+\"|'[^']+'|[^\s,;\"'\}\]]+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    # Cookie / Set-Cookie 头或键值
    (
        re.compile(
            r"([\"']?(?:set-cookie|cookie)[\"']?\s*[:=]\s*)(?:\"[^\"]+\"|'[^']+'|[^\r\n\"'\}\]]+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    # aria2 JSON-RPC token:...
    (re.compile(r"(token:)[^\s\"',\]\}]+", re.IGNORECASE), r"\1***"),
)


def redact_secrets(text: str) -> str:
    """对最终日志输出字符串做大小写不敏感全量脱敏（一次覆盖 msg/args/exc_text）。"""
    out = text
    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class RedactingFormatter(logging.Formatter):
    """通用脱敏 Formatter：对 super().format(record) 的完整输出统一打码。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


class RedactingAccessFormatter(AccessFormatter):
    """uvicorn access formatter：将 request line 中的 api_key 等凭据脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


class RedactingDefaultFormatter(DefaultFormatter):
    """uvicorn default formatter：WebSocket 握手及错误堆栈里的凭据统一脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def uvicorn_log_config() -> dict:
    """基于 uvicorn 默认 LOGGING_CONFIG，替换 access/default formatter 为脱敏版。"""
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    access = config["formatters"].get("access")
    if access:
        access = dict(access)
        access["()"] = "magnet_harvester.logger.RedactingAccessFormatter"
        config["formatters"]["access"] = access
    default = config["formatters"].get("default")
    if default:
        default = dict(default)
        default["()"] = "magnet_harvester.logger.RedactingDefaultFormatter"
        config["formatters"]["default"] = default
    return config


# ── Console & File formatters ──────────────────────────


class _ColorlessConsoleFormatter(RedactingFormatter):
    """Clean console formatter — timestamps, level, message (no ANSI, redacted)."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        )


class _DetailFormatter(RedactingFormatter):
    """Full-detail formatter for log files — includes module, line number (redacted)."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] %(name)s:%(lineno)d: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )


# ── Public API ─────────────────────────────────


def configure_logging(
    level: str = "INFO",
    log_file: str | None = None,
    max_bytes: int = 10 * 1024 * 1024,  # 10 MB
    backup_count: int = 3,
    quiet_third_party: bool = True,
) -> None:
    """Configure application-wide logging with universal secret redaction."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    for handler in list(root.handlers):
        handler.close()
        root.removeHandler(handler)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(root.level)
    console.setFormatter(_ColorlessConsoleFormatter())
    root.addHandler(console)

    if log_file:
        path = Path(log_file)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                str(path),
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(_DetailFormatter())
            root.addHandler(file_handler)
        except OSError:
            root.warning("无法创建或写入文件日志 %s，跳过文件日志", path)

    if quiet_third_party:
        _quiet_logger("httpx", logging.WARNING)
        _quiet_logger("httpcore", logging.WARNING)
        _quiet_logger("urllib3", logging.WARNING)
        _quiet_logger("charset_normalizer", logging.WARNING)
        _quiet_logger("scrapling", logging.WARNING)
        _quiet_logger("playwright", logging.WARNING)


def _quiet_logger(name: str, level: int = logging.WARNING) -> None:
    logging.getLogger(name).setLevel(level)
