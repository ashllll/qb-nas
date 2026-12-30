"""Docker 镜像构建配置、根 .dockerignore 与多阶段 uv 契约校验（#53 / P1-23）。"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from deploy.lib_env import render_template
from magnet_harvester.classifier.keyword_recognizer import KeywordCategoryRecognizer

ROOT = Path(__file__).resolve().parent.parent


def test_dockerfile_copies_keyword_config_and_uses_multistage_uv():
    dockerfile = (ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
    code_lines = "\n".join(
        line for line in dockerfile.splitlines() if not line.lstrip().startswith("#")
    )
    assert "COPY --chown=1000:1001 config ./config" in code_lines
    assert "AS builder" in code_lines
    assert "AS runtime" in code_lines
    assert "uv sync --frozen --no-dev --no-install-project" in code_lines
    assert "--no-editable" not in code_lines
    assert 'PATH="/app/.venv/bin:$PATH"' in code_lines
    assert "groupadd -g 1001" in code_lines
    assert "useradd -u 1000 -g 1001" in code_lines
    assert "@sha256:" in code_lines


def test_root_dockerignore_passes_required_files_and_legacy_file_removed():
    assert not (ROOT / "deploy/docker/dockerignore").exists()
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    # 目录级排除（config/）无法再用 ! 放行里面的单个文件，所以必须按文件排除
    assert "config/" not in lines
    assert "config/*" in lines
    assert "!config/category_keywords.json" in lines
    # 打包元数据必须放行，否则 editable uv sync 失败
    for required in ("!README.md", "!LICENSE", "!pyproject.toml", "!uv.lock"):
        assert required in lines, f".dockerignore 必须放行 {required}"


def test_repo_keyword_config_classifies_known_seed():
    recognizer = KeywordCategoryRecognizer()
    assert recognizer.recognize("Ubuntu.24.04.Desktop.iso") == {
        "category": "软件",
        "save_path": "软件",
        "keyword": "ubuntu",
    }


def test_compose_nobuild_raw_yaml_parseable_for_dependabot():
    raw = (ROOT / "deploy/docker/compose.nobuild.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)
    image = parsed["services"]["center"]["image"]
    assert isinstance(image, str)
    assert image.startswith("python:3.11-slim@sha256:")


def test_compose_nobuild_rendered_yaml_valid_and_complete():
    raw = (ROOT / "deploy/docker/compose.nobuild.yaml").read_text(encoding="utf-8")
    mapping = {
        "PROJECT": "qb-nas",
        "CONTAINER": "qb-nas-center",
        "PREFIX": "/srv/qb-nas",
        "APP": "/srv/qb-nas/app",
        "CONFIG_DIR": "/srv/qb-nas/config",
        "DATA_DIR": "/srv/qb-nas/data",
        "LOG_DIR": "/srv/qb-nas/logs",
        "BIND_IP": "192.0.2.10",
        "HOST_PORT": "8899",
        "PYPI_INDEX": "https://pypi.example.com/simple/",
    }
    rendered = render_template(raw, mapping, escape_dollars=True)
    assert not re.search(r"@@[A-Z0-9_]+@@", rendered)

    parsed = yaml.safe_load(rendered)
    assert parsed["name"] == "qb-nas"
    center = parsed["services"]["center"]
    assert center["container_name"] == "qb-nas-center"
    assert center["ports"] == ["192.0.2.10:8899:8899"]
    assert center["volumes"] == [
        "/srv/qb-nas/app:/app:ro",
        "/srv/qb-nas/venv:/venv",
        "/srv/qb-nas/config:/config",
        "/srv/qb-nas/data:/data",
        "/srv/qb-nas/logs:/logs",
    ]
    assert center["environment"]["PYPI_INDEX"] == "https://pypi.example.com/simple/"
