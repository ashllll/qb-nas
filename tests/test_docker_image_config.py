"""Docker 镜像构建配置、根 .dockerignore 与多阶段 uv 契约校验（#53 / P1-23）。"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from hypothesis import given
from hypothesis import strategies as st
import pytest

from deploy.lib_env import (
    _cli,
    extract_compose_dns,
    inject_compose_dns,
    render_template,
    sanitize_dns_servers,
)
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
    assert "dns" not in center


def test_sanitize_dns_servers_filters_unsafe_and_deduplicates():
    valid, rejected = sanitize_dns_servers(
        "192.0.2.1, 198.51.100.53  192.0.2.1, 2001:db8::53, "
        "127.0.0.1, ::1, ::ffff:127.0.0.1, 0.0.0.0, ::, "
        "169.254.1.1, fe80::1, 224.0.0.1, 192.0.2.0/24, dns.example.com"
    )
    assert valid == ["192.0.2.1", "198.51.100.53", "2001:db8::53"]
    assert rejected == [
        "127.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "0.0.0.0",
        "::",
        "169.254.1.1",
        "fe80::1",
        "224.0.0.1",
        "192.0.2.0/24",
        "dns.example.com",
    ]


@pytest.mark.parametrize(
    "tpl_rel",
    [
        "deploy/compose.yaml.tpl",
        "deploy/compose.prebuilt.yaml.tpl",
        "deploy/docker/compose.nobuild.yaml",
    ],
)
def test_compose_templates_optional_dns_injection_roundtrip(tpl_rel: str, tmp_path: Path):
    tpl_path = ROOT / tpl_rel
    out_path = tmp_path / "compose.yaml"
    base_args = [
        "PROJECT=qb-nas",
        "APP=/srv/qb-nas/app",
        "IMAGE=qb-nas-center:local",
        "CONTAINER=qb-nas-center",
        "CONFIG_DIR=/srv/qb-nas/config",
        "PREFIX=/srv/qb-nas",
        "BIND_IP=192.0.2.10",
        "HOST_PORT=8899",
        "DATA_DIR=/srv/qb-nas/data",
        "LOG_DIR=/srv/qb-nas/logs",
        "PYPI_INDEX=https://pypi.example.com/simple/",
        "WITH_BROWSER=0",
        "GIT_COMMIT=abcdef1",
    ]
    assert _cli(["lib_env.py", "render-compose", str(tpl_path), str(out_path), *base_args]) == 0
    parsed_no_dns = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    assert "dns" not in parsed_no_dns["services"]["center"]

    rc = _cli(
        [
            "lib_env.py",
            "render-compose",
            str(tpl_path),
            str(out_path),
            *base_args,
            "CONTAINER_DNS=192.0.2.1,192.0.2.10",
        ]
    )
    assert rc == 0
    rendered_text = out_path.read_text(encoding="utf-8")
    parsed_dns = yaml.safe_load(rendered_text)
    assert parsed_dns["services"]["center"]["dns"] == ["192.0.2.1", "192.0.2.10"]
    assert extract_compose_dns(rendered_text) == ["192.0.2.1", "192.0.2.10"]

    with pytest.raises(ValueError, match="CONTAINER_DNS"):
        _cli(
            [
                "lib_env.py",
                "render-compose",
                str(tpl_path),
                str(out_path),
                *base_args,
                "CONTAINER_DNS=127.0.0.1",
            ]
        )

    with pytest.raises(ValueError, match="CONTAINER_DNS"):
        _cli(
            [
                "lib_env.py",
                "render-compose",
                str(tpl_path),
                str(out_path),
                *base_args,
                "CONTAINER_DNS=192.0.2.1\n",
            ]
        )


@given(
    octets=st.lists(
        st.tuples(
            st.sampled_from([192, 198, 203]),
            st.integers(min_value=1, max_value=254),
        ),
        min_size=1,
        max_size=4,
    )
)
def test_property_inject_extract_compose_dns_roundtrip(octets: list[tuple[int, int]]):
    ips = []
    for prefix, host in octets:
        if prefix == 192:
            ips.append(f"192.0.2.{host}")
        elif prefix == 198:
            ips.append(f"198.51.100.{host}")
        else:
            ips.append(f"203.0.113.{host}")
    expected = list(dict.fromkeys(ips))
    raw = (ROOT / "deploy/docker/compose.nobuild.yaml").read_text(encoding="utf-8")
    base = render_template(
        raw,
        {
            "PROJECT": "qb-nas",
            "CONTAINER": "qb-nas-center",
            "PREFIX": "/srv/qb-nas",
            "APP": "/srv/qb-nas/app",
            "CONFIG_DIR": "/srv/qb-nas/config",
            "DATA_DIR": "/srv/qb-nas/data",
            "LOG_DIR": "/srv/qb-nas/logs",
            "BIND_IP": "192.0.2.10",
            "HOST_PORT": "8899",
            "PYPI_INDEX": "",
        },
        escape_dollars=True,
    )
    injected = inject_compose_dns(base, ips)
    parsed = yaml.safe_load(injected)
    assert parsed["services"]["center"]["dns"] == expected
    assert extract_compose_dns(injected) == expected
