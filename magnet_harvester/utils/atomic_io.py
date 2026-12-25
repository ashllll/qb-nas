"""共享原子文件与 `.env` 持久化工具（基于 `python-dotenv` + 跨平台安全原子替换）。

统一解决：
- 同目录临时文件 + 立即关闭 fd（兼容 Windows `os.replace` 与 `python-dotenv.set_key`）
- `.env` 写入前清除同名重复键，避免重启后旧重复键覆盖新值
- POSIX 强制 0o600 权限 + 文件/目录 fsync，杜绝半写、权限泄漏与临时文件残留
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Mapping

from dotenv import set_key


def _is_env_key_match(line: str, target_keys: set[str]) -> bool:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return False
    if stripped.startswith("export "):
        return False
    left, _, _ = stripped.partition("=")
    parts = left.strip().split()
    key = parts[-1] if parts else ""
    return bool(key) and key in target_keys


def _fsync_file(path: Path) -> None:
    try:
        with open(path, "r+b") as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def _fsync_dir(directory: Path) -> None:
    if sys.platform == "win32":
        return
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _chmod_private(path: Path, mode: int | None) -> None:
    if mode is None or sys.platform == "win32":
        return
    if hasattr(os, "chmod"):
        os.chmod(path, mode)


def atomic_write_text(path: Path, text: str, *, mode: int | None = 0o600) -> None:
    """同目录临时文件 → 写盘 fsync → 设权限 → 原子替换 → 目录 fsync。"""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd: int | None = None
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)
        tmp_path = Path(tmp_name)
        if mode is not None and sys.platform != "win32" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod_private(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(directory)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_update_env_file(
    path: Path,
    updates: Mapping[str, str],
    *,
    mode: int = 0o600,
) -> None:
    """使用 `python-dotenv` 原子更新 `.env` 键：去重同名旧键、保留注释与无关配置、600 权限落盘。"""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    existing_lines = (
        path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    )
    target_keys = set(updates.keys())

    # 清除待更新键的所有重复出现，只保留每个待更新键的首次位置占位，
    # 再由 python-dotenv.set_key 规范转义写出，彻底根治重复键导致重启回滚。
    seen_targets: set[str] = set()
    cleaned_lines: list[str] = []
    for line in existing_lines:
        if _is_env_key_match(line, target_keys):
            stripped = line.lstrip()
            key = stripped.partition("=")[0].strip().split()[-1]
            if key in seen_targets:
                continue
            seen_targets.add(key)
        cleaned_lines.append(line)

    fd: int | None = None
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)
        tmp_path = Path(tmp_name)
        os.close(fd)
        fd = None

        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(cleaned_lines))

        for key, value in updates.items():
            set_key(str(tmp_path), key, value, quote_mode="always", encoding="utf-8")

        _chmod_private(tmp_path, mode)
        _fsync_file(tmp_path)
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(directory)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
