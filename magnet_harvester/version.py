"""单一事实源版本号读取（P3-6）：优先 importlib.metadata，回退 stdlib tomllib。"""

from __future__ import annotations

import tomllib
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as dist_version
from pathlib import Path

from magnet_harvester.paths import resolve_app_root

PACKAGE_NAME = "magnet-harvester"
_FALLBACK_VERSION = "0.0.0"


def read_pyproject_version(pyproject_path: Path | None = None) -> str:
    """从 pyproject.toml 读取 [project].version。"""
    path = pyproject_path or (resolve_app_root() / "pyproject.toml")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        ver = data.get("project", {}).get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except (OSError, tomllib.TOMLDecodeError, AttributeError):
        pass
    return _FALLBACK_VERSION


@lru_cache(maxsize=1)
def get_version() -> str:
    """返回服务语义化版本号：先查已安装发行元数据，再回退 pyproject.toml。"""
    try:
        installed = dist_version(PACKAGE_NAME)
        if installed:
            return installed
    except PackageNotFoundError:
        pass
    return read_pyproject_version()
