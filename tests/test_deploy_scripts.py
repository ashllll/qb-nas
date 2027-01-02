"""deploy/uninstall.sh 的根目录校验：--prefix 不安全时必须在任何 rm 之前退出。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "uninstall.sh"


def _find_bash() -> str | None:
    """在 Windows 上优先选择 Git Bash，避免命中不识别盘符的 WSL WindowsApps bash.exe。"""
    if sys.platform == "win32":
        git = shutil.which("git")
        candidates: list[Path] = []
        if git:
            git_root = Path(git).resolve().parent.parent
            candidates.extend(
                [git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"]
            )
        candidates.extend(
            [
                Path(r"C:\Program Files\Git\bin\bash.exe"),
                Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
            ]
        )
        for cand in candidates:
            if cand.exists():
                return str(cand)
        return None
    return shutil.which("bash")


def _to_bash_path(path: Path | str) -> str:
    text = str(path)
    if sys.platform == "win32" and len(text) >= 2 and text[1] == ":":
        drive = text[0].lower()
        rest = text[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return text.replace("\\", "/")


BASH = _find_bash()


def _run(prefix: str, *args: str, tmp_base: Path | None = None) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    stub_root = tmp_base or Path(os.environ.get("PYTEST_TMP", "/tmp"))
    stub = stub_root / "deploy-stub"
    # 一个必然失败的 docker：脚本会走「跳过 docker 操作」分支，删除逻辑仍会执行
    stub.mkdir(parents=True, exist_ok=True)
    docker = stub / "docker"
    docker.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    docker.chmod(0o755)
    env = dict(os.environ)
    if sys.platform == "win32":
        # Git Bash 路径需要保留 /usr/bin 且优先放 stub
        bash_bin = str(Path(BASH).resolve().parent)
        env["PATH"] = f"{stub};{bash_bin};{env.get('PATH', '')}"
        env["MSYS_NO_PATHCONV"] = "1"
        env["MSYS2_ARG_CONV_EXCL"] = "*"
    else:
        env["PATH"] = f"{stub}:/usr/bin:/bin:/usr/sbin:/sbin"
    return subprocess.run(
        [BASH, _to_bash_path(SCRIPT), "--prefix", prefix, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_refuses_root_prefix(tmp_path: Path) -> None:
    r = _run("/", "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode != 0
    assert "至少两级" in r.stderr


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("prefix", ["//", "///", "////", "/vol3", "/vol3/1000/../../.."])
def test_refuses_single_level_slashes_and_dotdot(tmp_path: Path, prefix: str) -> None:
    r = _run(prefix, "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode != 0, prefix
    assert "✗" in r.stderr, prefix
    if prefix.strip("/"):
        assert prefix.rstrip("/") in r.stderr, prefix


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("prefix", ["/vol3/1000", "/etc/nginx", "/usr/local", "/home/alice"])
def test_refuses_volume_root_and_system_dirs(tmp_path: Path, prefix: str) -> None:
    r = _run(prefix, "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode != 0, prefix
    assert "✗" in r.stderr, prefix


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize(
    "prefix",
    [
        "/tmp",
        "/private",
        "/private/tmp",
        "/private/etc/nginx",
        "/private/var/folders/zz",
        "/etc/nginx",
        "/Users/alice",
        "/System/Library",
    ],
)
def test_refuses_macos_tmp_private_and_user_roots_even_with_allow_any_disk(
    tmp_path: Path, prefix: str
) -> None:
    r = _run(prefix, "--allow-any-disk", "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode != 0, prefix
    assert "✗" in r.stderr, prefix


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_install_rejects_invalid_dns_before_touching_prefix(tmp_path: Path) -> None:
    assert BASH is not None
    install_sh = ROOT / "deploy" / "install.sh"
    target = tmp_path / "never-created-prefix"
    env = dict(os.environ)
    if sys.platform == "win32":
        env["MSYS_NO_PATHCONV"] = "1"
        env["MSYS2_ARG_CONV_EXCL"] = "*"
    r = subprocess.run(
        [
            BASH,
            _to_bash_path(install_sh),
            "--prefix",
            _to_bash_path(target),
            "--allow-any-disk",
            "--prepare",
            "--dns",
            "127.0.0.1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )
    assert r.returncode != 0
    assert not target.exists()


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_refuses_purge_without_managed_marker(tmp_path: Path) -> None:
    unrelated = tmp_path / "important-user-data"
    unrelated.mkdir(parents=True)
    (unrelated / "photo.jpg").write_text("keep")

    r = _run(_to_bash_path(unrelated), "--allow-any-disk", "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode != 0
    assert (unrelated / "photo.jpg").exists()


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_keeps_data_and_removes_program(tmp_path: Path) -> None:
    prefix = tmp_path / "qb-nas"
    (prefix / "app").mkdir(parents=True)
    (prefix / "app" / "main.py").write_text("x")
    (prefix / "run").mkdir()
    (prefix / "compose.yaml").write_text("services: {}\n")
    (prefix / "data").mkdir()
    (prefix / "data" / "magnet_items.db").write_text("db")
    (prefix / "api-key.txt").write_text("key")

    r = _run(_to_bash_path(prefix), tmp_base=tmp_path)
    assert r.returncode == 0, r.stderr
    assert not (prefix / "app").exists()
    assert not (prefix / "run").exists()
    assert not (prefix / "compose.yaml").exists()
    assert (prefix / "data" / "magnet_items.db").read_text() == "db"
    assert (prefix / "api-key.txt").read_text() == "key"


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_purge_succeeds_with_managed_marker_and_allow_any_disk(tmp_path: Path) -> None:
    prefix = tmp_path / "qb-nas-managed"
    (prefix / "app").mkdir(parents=True)
    (prefix / ".qb-nas-managed").write_text("managed-by=qb-nas-install\n")

    r = _run(_to_bash_path(prefix), "--allow-any-disk", "--purge", "--yes", tmp_base=tmp_path)
    assert r.returncode == 0, r.stderr
    assert not prefix.exists()


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("purge", [False, True])
def test_unrelated_compose_is_not_an_ownership_marker(tmp_path: Path, purge: bool) -> None:
    prefix = tmp_path / "unrelated"
    (prefix / "app").mkdir(parents=True)
    (prefix / "compose.yaml").write_text("services: {}\n")
    (prefix / "app" / "keep").write_text("keep")
    args = ["--allow-any-disk", "--yes"]
    if purge:
        args.append("--purge")
    r = _run(_to_bash_path(prefix), *args, tmp_base=tmp_path)
    assert r.returncode != 0
    assert (prefix / "app" / "keep").read_text() == "keep"


@pytest.mark.skipif(BASH is None, reason="需要 bash")
def test_uninstall_keeps_recovery_files(tmp_path: Path) -> None:
    prefix = tmp_path / "managed"
    snapshot = prefix / "run" / "pre-upgrade.example"
    snapshot.mkdir(parents=True)
    (snapshot / "env").write_text("keep")
    (snapshot.parent / "pre-upgrade.000").write_text("unrelated")
    (prefix / ".qb-nas-managed").write_text("managed-by=qb-nas-import\n")
    r = _run(_to_bash_path(prefix), tmp_base=tmp_path)
    assert r.returncode == 0, r.stderr
    assert (snapshot / "env").read_text() == "keep"


@pytest.mark.skipif(BASH is None or sys.platform == "win32", reason="NAS shell test")
@pytest.mark.parametrize("profile", ["test", "production", "link", "legacy", "unmarked"])
def test_purge_test_profile_never_removes_live_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    live = tmp_path / "live"
    live.mkdir()
    marker = "managed-by=qb-nas-install\n"
    (live / ".qb-nas-managed").write_text(marker)
    (live / "library").write_text("keep")
    monkeypatch.setenv("QB_NAS_PREFIX", str(live) + "/")
    target = tmp_path / "live-test"
    if profile == "link":
        target.symlink_to(live)
    else:
        target.mkdir()
        body = marker + (f"profile={profile}\n" if profile in ("test", "production") else "")
        (target / ".qb-nas-managed").write_text(body)
        if profile == "legacy":
            (target / "compose.yaml").write_text(
                "name: qb-nas-test\nservices:\n  center:\n    container_name: qb-nas-center-test\n"
            )
    proc = _run(str(live), "--test", "--purge", "--yes", tmp_base=tmp_path)
    assert (live / "library").read_text() == "keep"
    assert (proc.returncode == 0) == (profile in ("test", "legacy"))
    assert target.exists() == (profile not in ("test", "legacy"))
