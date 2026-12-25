"""下载器保存路径的安全处理（基于 pathvalidate universal + PurePosixPath）。"""

from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath

from pathvalidate import sanitize_filename


def _safe_fs_segment(name: str) -> str:
    """把分类名净化为单个跨平台（含 Windows SMB）安全路径段，杜绝目录穿越与纯空格/点。"""
    raw = str(name or "")
    # 将所有路径分隔符、冒号、控制字符及 Windows 禁用字符统一替换为下划线
    cleaned = sanitize_filename(raw, platform="universal", replacement_text="_")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned or cleaned in {".", ".."}:
        return "uncategorized"
    return cleaned


def _resolve_relative_save_path(base: str, relative_path: str) -> str:
    """校验相对路径或子路径绝不逃逸基础下载目录（PurePosixPath.is_relative_to）。"""
    base_norm = posixpath.normpath(base)
    candidate_norm = posixpath.normpath(posixpath.join(base_norm, relative_path))
    base_pure = PurePosixPath(base_norm)
    candidate_pure = PurePosixPath(candidate_norm)
    if not candidate_pure.is_relative_to(base_pure):
        raise ValueError("保存路径不能逃逸基础下载目录")
    return candidate_norm
