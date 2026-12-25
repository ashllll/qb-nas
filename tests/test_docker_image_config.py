"""Docker 镜像构建配置、根 .dockerignore 与多阶段 uv 契约校验（#53 / P1-23）。"""

from pathlib import Path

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
