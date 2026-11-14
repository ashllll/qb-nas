"""下载器保存路径的安全处理（纯逻辑，不依赖 HTTP 客户端）。"""

from __future__ import annotations

import posixpath
import re


def _safe_fs_segment(name: str) -> str:
    """把分类名压成单个本地路径段，避免 FS_BASE_PATH 下目录穿越。"""
    safe = re.sub(r'[\\/:\0<>"|?*]+', "_", name).strip().strip(".")
    safe = re.sub(r"\s+", " ", safe)
    return safe or "uncategorized"


def _resolve_relative_save_path(base: str, relative_path: str) -> str:
    base_path = posixpath.normpath(base)
    candidate = posixpath.normpath(posixpath.join(base_path, relative_path))
    base_prefix = base_path.rstrip("/") + "/"
    if candidate != base_path and not candidate.startswith(base_prefix):
        raise ValueError("保存路径不能逃逸基础下载目录")
    return candidate
