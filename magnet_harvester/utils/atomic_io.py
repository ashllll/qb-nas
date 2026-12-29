"""共享原子文件与 `.env` 持久化工具（基于 `python-dotenv` + 跨平台安全原子替换）。"""

from __future__ import annotations

import io
import os
import re
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from dotenv import dotenv_values
from dotenv.parser import parse_stream

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _extract_env_key(line: str) -> str | None:
    stripped = line.lstrip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    if stripped.startswith(("export ", "export\t")):
        stripped = stripped[6:].lstrip()
    key = stripped.partition("=")[0].strip()
    return key if _ENV_KEY_RE.match(key) else None


def _is_env_key_match(line: str, target_keys: set[str]) -> bool:
    key = _extract_env_key(line)
    return key is not None and key in target_keys


def _format_env_value(value: str) -> str:
    """双引号安全编码：兼容 python-dotenv 1.2.x (interpolate=False) 与 deploy/lib_env.py，保留尾随反斜杠。"""
    if "\x00" in value:
        raise ValueError(".env 配置值不能包含空字节 (NUL)")
    escaped = (
        value.replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace('"', '\\"')
    )
    return f'"{escaped}"'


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


def _leading_newlines(block: str) -> str:
    idx = 0
    out: list[str] = []
    while idx < len(block):
        if block[idx] == "\n":
            out.append("\n")
            idx += 1
        elif block[idx : idx + 2] == "\r\n":
            out.append("\n")
            idx += 2
        else:
            break
    return "".join(out)


def atomic_update_env_file(path: Path, updates: Mapping[str, str], *, mode: int = 0o600) -> None:
    """原子更新 `.env` 键：剥离 UTF-8 BOM、整块替换/去重多行引号旧键、无损转义并做全量往返校验。"""
    for key, val in updates.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"非法的 .env 键名: {key!r}")
        if "\x00" in val:
            raise ValueError(f"{key} 包含非法空字节")

    existing_text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    existing_parsed = (
        dotenv_values(stream=io.StringIO(existing_text), interpolate=False) if existing_text else {}
    )
    target_keys = set(updates.keys())
    replaced_keys: set[str] = set()
    output_chunks: list[str] = []

    if existing_text:
        for binding in parse_stream(io.StringIO(existing_text)):
            raw_block = binding.original.string
            leading_nl = _leading_newlines(raw_block)
            key = binding.key
            if key is None and binding.error:
                key = _extract_env_key(raw_block[len(leading_nl) :])
            if key is not None and key in target_keys:
                if key in replaced_keys:
                    continue
                replaced_keys.add(key)
                output_chunks.append(f"{leading_nl}{key}={_format_env_value(updates[key])}\n")
            else:
                output_chunks.append(raw_block)

    if output_chunks and not output_chunks[-1].endswith(("\n", "\r")):
        output_chunks.append("\n")

    for key, value in updates.items():
        if key not in replaced_keys:
            output_chunks.append(f"{key}={_format_env_value(value)}\n")

    rendered = "".join(output_chunks)
    parsed = dotenv_values(stream=io.StringIO(rendered), interpolate=False)
    for key, expected in updates.items():
        if parsed.get(key) != expected:
            raise ValueError(f".env 序列化往返校验失败: {key}")
    for key, expected in existing_parsed.items():
        if key not in target_keys and (key not in parsed or parsed[key] != expected):
            raise ValueError(f".env 更新破坏了非目标键: {key}")
    extra_keys = set(parsed.keys()) - set(existing_parsed.keys()) - target_keys
    if extra_keys:
        raise ValueError(f".env 更新引入了意外键: {sorted(extra_keys)}")

    atomic_write_text(path, rendered, mode=mode)
