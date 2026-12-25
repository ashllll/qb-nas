"""Runtime dependency manifest consistency tests."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _dependency_name(spec: str) -> str:
    return re.split(r"[<>=!~;\[]", spec, maxsplit=1)[0].strip().lower().replace("_", "-")


def _normalize_export_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_requirements_matches_uv_export_zero_drift():
    """requirements.txt 必须与 uv export --frozen --no-dev --no-emit-project --no-hashes 零漂移。"""
    req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    # 严禁出现 editable/项目自引用（-e . 会在只读 /app:ro 挂载下触发 Read-only file system）
    assert not any(
        line.strip().startswith(("-e ", "magnet-harvester")) for line in req_text.splitlines()
    )
    if shutil.which("uv"):
        exported = subprocess.run(
            [
                "uv",
                "export",
                "--frozen",
                "--no-dev",
                "--no-emit-project",
                "--no-hashes",
                "--format",
                "requirements-txt",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout
        assert _normalize_export_lines(req_text) == _normalize_export_lines(exported)
    else:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        pyproject_deps = {_dependency_name(spec) for spec in pyproject["project"]["dependencies"]}
        requirements = {_dependency_name(line) for line in _normalize_export_lines(req_text)}
        assert pyproject_deps <= requirements


def test_pyproject_pins_python_upper_bound_and_splits_browser_extra():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["requires-python"] == ">=3.11,<3.15"
    deps = pyproject["project"]["dependencies"]
    assert not any("scrapling[fetchers]" in d for d in deps)
    assert any(_dependency_name(d) == "scrapling" for d in deps)
    assert any(_dependency_name(d) == "curl-cffi" for d in deps)
    assert not any(_dependency_name(d) == "playwright" for d in deps)
    browser_deps = pyproject["project"]["optional-dependencies"]["browser"]
    assert any(_dependency_name(d) == "playwright" for d in browser_deps)


def test_npm_quality_gate_uses_cross_platform_python_launcher():
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    assert package["scripts"]["lint"].startswith("node scripts/run-python.cjs ")
    assert "ruff format --check" in package["scripts"]["lint"]
    assert package["scripts"]["test"].startswith("node scripts/run-python.cjs ")
    assert package["scripts"]["coverage"].startswith("node scripts/run-python.cjs ")
    assert "--cov" in package["scripts"]["coverage"]
    assert package["scripts"]["lock:check"] == "uv lock --check"
    assert package["scripts"]["check"] == ("npm run lock:check && npm run lint && npm run coverage")
    assert ".venv/bin" not in str(package["scripts"])


def test_coverage_gate_is_declared_in_dev_dependencies():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_dependencies = {
        _dependency_name(spec) for spec in pyproject["project"]["optional-dependencies"]["dev"]
    }

    assert "pytest-cov" in dev_dependencies
    assert pyproject["tool"]["coverage"]["run"]["source"] == ["magnet_harvester"]
    assert pyproject["tool"]["coverage"]["report"]["fail_under"] >= 79


def test_uv_lock_tracks_all_declared_dependencies():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project = next(package for package in lock["package"] if package["name"] == "magnet-harvester")
    locked_names = {
        dependency["name"].lower().replace("_", "-")
        for dependency in project["metadata"]["requires-dist"]
    }
    declared = {
        _dependency_name(spec)
        for spec in (
            pyproject["project"]["dependencies"]
            + pyproject["project"]["optional-dependencies"]["dev"]
            + pyproject["project"]["optional-dependencies"]["browser"]
        )
    }

    assert project["source"] == {"editable": "."}
    assert locked_names == declared


def test_python_launcher_forwards_child_exit_code():
    result = subprocess.run(
        ["node", "scripts/run-python.cjs", "-c", "import sys; sys.exit(7)"],
        cwd=ROOT,
        check=False,
    )

    assert result.returncode == 7


def test_python_launcher_fails_clearly_without_local_virtualenv(tmp_path):
    result = subprocess.run(
        ["node", str(ROOT / "scripts" / "run-python.cjs"), "--version"],
        cwd=tmp_path,
        check=False,
        text=True,
        capture_output=True,
    )

    expected = ".venv\\Scripts\\python.exe" if sys.platform == "win32" else ".venv/bin/python"
    assert result.returncode != 0
    assert f"Python virtual environment not found: {expected}" in result.stderr
