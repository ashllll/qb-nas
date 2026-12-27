"""共享原子文件与 `.env` 持久化工具（基于 `python-dotenv` + 跨平台安全原子替换）。"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from dotenv import set_key


def _is_env_key_match(line: str, target_keys: set[str]) -> bool:
    stripped = line.lstrip()
    if (
        not stripped
        or stripped.startswith("#")
        or "=" not in stripped
        or stripped.startswith("export ")
    ):
        return False
    parts = stripped.partition("=")[0].strip().split()
    return bool(parts) and parts[-1] in target_keys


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
    if mode is not None and sys.platform != "win32" and hasattr(os, "chmod"):
        os.chmod(path, mode)


def _atomic_replace(
    path: Path, writer: Callable[[Path], None], *, mode: int | None = 0o600
) -> None:
    """共享原子落盘骨架：同目录临时文件 → 写入 → 权限 → fsync → os.replace → 目录 fsync。"""
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)
    tmp_path: Path | None = Path(tmp_name)
    try:
        if mode is not None and sys.platform != "win32" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        os.close(fd)
        fd = -1
        writer(tmp_path)
        _chmod_private(tmp_path, mode)
        try:
            with open(tmp_path, "r+b") as handle:
                os.fsync(handle.fileno())
        except OSError:
            pass
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(directory)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, *, mode: int | None = 0o600) -> None:
    """同目录临时文件 → 写盘 fsync → 设权限 → 原子替换 → 目录 fsync。"""
    _atomic_replace(
        path,
        lambda p: p.write_text(text, encoding="utf-8", newline="\n"),
        mode=mode,
    )


def atomic_update_env_file(path: Path, updates: Mapping[str, str], *, mode: int = 0o600) -> None:
    """使用 `python-dotenv` 原子更新 `.env` 键：去重同名旧键、保留注释与无关配置、600 权限落盘。"""
    existing_lines = (
        path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    )
    target_keys = set(updates.keys())
    seen_targets: set[str] = set()
    cleaned_lines: list[str] = []
    for line in existing_lines:
        if _is_env_key_match(line, target_keys):
            key = line.lstrip().partition("=")[0].strip().split()[-1]
            if key in seen_targets:
                continue
            seen_targets.add(key)
        cleaned_lines.append(line)
    base_content = "".join(cleaned_lines)

    def _write_env(tmp_path: Path) -> None:
        tmp_path.write_text(base_content, encoding="utf-8", newline="\n")
        for key, value in updates.items():
            set_key(str(tmp_path), key, value, quote_mode="always", encoding="utf-8")

    _atomic_replace(path, _write_env, mode=mode)
