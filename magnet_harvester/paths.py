"""统一应用根目录解析（支持环境变量 ``APP_ROOT`` 覆盖）。"""

from __future__ import annotations

import os
from pathlib import Path


def resolve_app_root() -> Path:
    """返回项目根目录：优先读 ``APP_ROOT``，否则相对本文件向上两级定位。"""
    override = os.environ.get("APP_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


APP_ROOT: Path = resolve_app_root()
