"""Stage 4 属性测试：CI/Docker/部署脚本模板与 .env 编解码、ErrorHandler、版本单源与仓库卫生不变量。"""

from __future__ import annotations

import importlib.util
import logging
import math
import re
import tempfile
import tomllib
from pathlib import Path

import pytest
from dotenv import dotenv_values, set_key
from hypothesis import given, settings as h_settings, strategies as st

from magnet_harvester.api.ingest_routes import SERVICE_VERSION
from magnet_harvester.config import settings
from magnet_harvester.crawl_cli import _config_from_args, build_parser
from magnet_harvester.errors import ErrorCategory, ErrorHandler, ErrorSeverity
from magnet_harvester.main import app
from magnet_harvester.models import MagnetItem
from magnet_harvester.version import get_version, read_pyproject_version

ROOT = Path(__file__).resolve().parents[2]


def _load_lib_env():
    spec = importlib.util.spec_from_file_location("deploy_lib_env", ROOT / "deploy/lib_env.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LIB_ENV = _load_lib_env()

_SAFE_SINGLE_LINE_TEXT = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cc", "Cs"),
        blacklist_characters="\n\r\x00",
    ),
    min_size=0,
    max_size=48,
)


# ── P1-26：纯 Python 3 白名单模板渲染免疫 sed / envsubst / 递归占位符注入 ────


@h_settings(max_examples=40, deadline=None)
@given(
    v1=st.one_of(
        _SAFE_SINGLE_LINE_TEXT,
        st.sampled_from(
            [
                "a|b&c\\1$HOME",
                "@@SECOND@@",
                "${PYPI_INDEX:-http://evil}",
                "foo'bar\"baz`id`",
                "https://mirrors.aliyun.com/pypi/simple/?a=1&b=2",
            ]
        ),
    ),
    v2=_SAFE_SINGLE_LINE_TEXT,
)
def test_p1_26_template_renderer_immune_to_sed_and_recursive_injection_property(v1, v2):
    """单遍白名单渲染对 | & \\ $ 与嵌套 @@KEY@@ 100% 字面保真，零二次展开。"""
    template = "first=@@FIRST@@\nsecond=@@SECOND@@\nunknown=@@KEEP_ME@@\n"
    rendered = LIB_ENV.render_template(template, {"FIRST": v1, "SECOND": v2})
    assert rendered == f"first={v1}\nsecond={v2}\nunknown=@@KEEP_ME@@\n"


@h_settings(max_examples=20, deadline=None)
@given(
    prefix=st.text(alphabet="abc123", max_size=10),
    ctrl=st.sampled_from(["\n", "\r", "\x00", "\x1b"]),
    suffix=st.text(alphabet="xyz789", max_size=10),
)
def test_p1_26_template_and_env_reject_control_chars_property(prefix, ctrl, suffix):
    """含换行/回车/空字节等控制字符的输入必须被拒绝，阻断 .env 与 compose 注入。"""
    payload = f"{prefix}{ctrl}{suffix}"
    with pytest.raises(ValueError):
        LIB_ENV.validate_no_ctrl(payload, "param")
    with pytest.raises(ValueError):
        LIB_ENV.render_template("x=@@A@@", {"A": payload})


# ── P1-26：宿主机纯 stdlib .env 解码器与 python-dotenv 1.2.x 语义严格等价 ───


@h_settings(max_examples=40, deadline=None)
@given(
    value=st.text(
        alphabet=st.sampled_from(list("abcXYZ0123456789 _-./:@#?=&$'\"\\中文")),
        min_size=0,
        max_size=40,
    ),
)
def test_p1_26_host_dotenv_decoder_matches_python_dotenv_property(value):
    """deploy/lib_env.py 解码 python-dotenv 写入的任意复杂值（含单双引号/反斜杠/#/$）必与 python-dotenv 完全一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        env_path = Path(tmp) / "test.env"
        env_path.write_text("", encoding="utf-8")
        set_key(str(env_path), "TEST_KEY", value, quote_mode="always")
        expected = dotenv_values(env_path, interpolate=False)["TEST_KEY"]
        actual = LIB_ENV.parse_dotenv(env_path.read_text(encoding="utf-8"))["TEST_KEY"]
        assert actual == expected == value


# ── P3-1：ErrorHandler 作为 logging.Handler 防递归、防双计、深拷贝与真 traceback ──


@h_settings(max_examples=20, deadline=None)
@given(
    msg=st.text(min_size=1, max_size=60),
    detail_val=st.text(min_size=1, max_size=30),
)
def test_p3_1_error_handler_logging_non_recursion_level_and_deepcopy_property(msg, detail_val):
    """ErrorHandler 挂上 logger 后：仅收集 WARNING+、record() 零递归零双计、返回记录深拷贝隔离。"""
    eh = ErrorHandler()
    assert isinstance(eh, logging.Handler)
    assert eh.level == logging.WARNING

    pkg_logger = logging.getLogger("magnet_harvester")
    err_logger = logging.getLogger("magnet_harvester.crawler")
    pkg_logger.addHandler(eh)
    try:
        # INFO / DEBUG 级别不淹没错误表
        err_logger.info("info noise: %s", msg)
        assert eh.get_error_stats()["total_errors"] == 0

        # 显式传入 exc（不在 except 块内）仍能记录真实异常文本，而非 "NoneType: None"
        explicit_exc = ValueError("explicit failure")
        eh.record(
            ErrorCategory.CRAWLER,
            ErrorSeverity.ERROR,
            msg,
            details={"nested": {"v": detail_val}},
            exc=explicit_exc,
        )
        stats = eh.get_error_stats()
        assert stats["total_errors"] == 1, "record() 发出的内部日志绝不可触发 emit() 双计或递归"
        recent = eh.get_recent_errors()
        assert len(recent) == 1
        assert recent[0].traceback is not None
        assert "ValueError: explicit failure" in recent[0].traceback
        assert "NoneType: None" not in recent[0].traceback

        # 深拷贝隔离：修改返回对象的嵌套字典不得污染内部存储
        recent[0].details["nested"]["v"] = "MUTATED"
        fresh = eh.get_recent_errors()
        assert fresh[0].details["nested"]["v"] == detail_val

        # 外部子 logger WARNING 日志经 emit() 自动收口
        err_logger.warning("sub-logger warning: %s", msg)
        assert eh.get_error_stats()["total_errors"] == 2
    finally:
        pkg_logger.removeHandler(eh)


# ── P3-1：clamp_progress 防 NaN / ±inf ───────────────────────────────────────


@h_settings(max_examples=50, deadline=None)
@given(raw=st.floats(allow_nan=True, allow_infinity=True))
def test_p3_1_clamp_progress_handles_nan_and_infinities_property(raw):
    """任意 IEEE-754 浮点（含 NaN/+inf/-inf）经 MagnetItem.clamp_progress 后必落于 [0.0, 100.0] 且有限。"""
    item = MagnetItem(
        hash="a" * 40,
        name="Test",
        magnet=f"magnet:?xt=urn:btih:{'a' * 40}",
        progress=raw,
    )
    assert math.isfinite(item.progress)
    assert 0.0 <= item.progress <= 100.0


# ── P3-2：crawl_cli 不得原地篡改全局 settings.crawler ─────────────────────────


@h_settings(max_examples=20, deadline=None)
@given(
    depth=st.integers(min_value=1, max_value=5),
    concurrency=st.integers(min_value=1, max_value=16),
    min_interval=st.floats(min_value=0.0, max_value=10.0, allow_nan=False, allow_infinity=False),
    no_browser=st.booleans(),
)
def test_p3_2_crawl_cli_does_not_mutate_global_settings_property(
    depth, concurrency, min_interval, no_browser
):
    """_config_from_args 必须经 dataclasses.replace 返回新副本，绝不修改全局 settings.crawler。"""
    before = (
        settings.crawler.max_depth,
        settings.crawler.browser_fallback,
        settings.crawler.per_host_concurrency,
        settings.crawler.per_host_min_interval,
    )
    argv = [
        "https://example.com",
        "--depth",
        str(depth),
        "--concurrency",
        str(concurrency),
        "--min-interval",
        str(min_interval),
    ]
    if no_browser:
        argv.append("--no-browser")
    args = build_parser().parse_args(argv)
    cfg = _config_from_args(args)
    after = (
        settings.crawler.max_depth,
        settings.crawler.browser_fallback,
        settings.crawler.per_host_concurrency,
        settings.crawler.per_host_min_interval,
    )
    assert cfg is not settings.crawler
    assert before == after


# ── P3-6：单一事实源版本与文档/元数据一致性 ──────────────────────────────────


def test_p3_6_single_source_version_and_docs_consistency():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared_version = pyproject["project"]["version"]
    assert "AI 分类" not in pyproject["project"]["description"]
    assert read_pyproject_version() == declared_version
    assert get_version() == declared_version
    assert app.version == declared_version
    assert SERVICE_VERSION == declared_version

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "可以留作历史记录" not in readme
    assert "按 `updated_at` 的 ISO 字符串字典序比较" not in readme
    assert "请删除废弃的旧 `QBIT_*`" in readme

    deploy_readme = (ROOT / "deploy/README.md").read_text(encoding="utf-8")
    assert "RedactingDefaultFormatter" not in deploy_readme
    assert "../.dockerignore" in deploy_readme


# ── P1-23 / P1-25 / P1-26 / P1-27 / P1-28 / P2-16 / P3-5 工程基建不变量 ─────


def test_stage4_ci_docker_deploy_scripts_and_repo_hygiene_invariants():
    # 1) .gitattributes 存在且锁定 LF/CRLF
    gitattr = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in gitattr
    assert "*.command text eol=lf" in gitattr
    assert "*.py text eol=lf" in gitattr
    assert "*.ps1 text eol=crlf" in gitattr

    # 2) CI gates.yml 所有 uses: 均固定 40 位 commit SHA，无裸 pip install，双镜像冒烟与 SwiftPM
    gates_yml = (ROOT / ".github/workflows/gates.yml").read_text(encoding="utf-8")
    uses_lines = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", gates_yml, flags=re.MULTILINE)
    assert len(uses_lines) >= 6
    for ref in uses_lines:
        assert re.search(r"@[0-9a-f]{40}$", ref), f"GitHub Action 未固定 40 位 SHA: {ref}"
    assert "astral-sh/setup-uv@" in gates_yml
    assert "uv sync --python 3.11 --extra dev --extra browser --locked" in gates_yml
    assert "pip-audit" in gates_yml
    assert "shellcheck" in gates_yml
    assert "hadolint" in gates_yml
    assert "WITH_BROWSER=0" in gates_yml and "WITH_BROWSER=1" in gates_yml
    assert "swift build" in gates_yml and "swift run QBNASSelftest" in gates_yml
    assert "pip install" not in gates_yml
    assert (ROOT / ".github/dependabot.yml").exists()

    # 3) compose.nobuild.yaml 原子就绪标记、TMPDIR 避开 /tmp 与转义变量
    nobuild = (ROOT / "deploy/docker/compose.nobuild.yaml").read_text(encoding="utf-8")
    assert "/venv/.deps-ready" in nobuild
    assert "TMPDIR=/venv/.tmp" in nobuild
    assert "$${PYPI_INDEX:-" in nobuild

    # 4) install.sh 去除旧 dockerignore 复制、使用 lib_env.py、--allow-any-disk 生效、回滚含 .env/compose、密钥仅首次打印
    install_sh = (ROOT / "deploy/install.sh").read_text(encoding="utf-8")
    install_code = "\n".join(
        line for line in install_sh.splitlines() if not line.lstrip().startswith("#")
    )
    assert "docker/dockerignore" not in install_code
    assert "lib_env.py" in install_code
    assert '[ "$ALLOW_ANY_DISK" = "1" ] || [ -d /vol3 ]' in install_code
    assert "list-keys" in install_code
    assert "sanitize-trusted-proxies" in install_code
    managed = install_code.split("LIVE=(", 1)[1].split(")", 1)[0].split()
    names = install_code.split("NAMES=(", 1)[1].split(")", 1)[0].split()
    files = dict(zip(names, managed, strict=True))
    assert files["env"] == '"$ENV_FILE"'
    assert files["compose"] == '"$COMPOSE"'
    assert files["nobuild"] == '"$PREFIX/compose.nobuild.yaml"'
    assert files["key"] == '"$PREFIX/api-key.txt"'
    assert 'if [ "$KEY_GENERATED" = "1" ]; then' in install_code

    # 5) 打包-导入包.sh 切 git archive、docker buildx linux/amd64、拒绝 0.0.0.0、用 compose.prebuilt.yaml.tpl
    pack_sh = (ROOT / "deploy/打包-导入包.sh").read_text(encoding="utf-8")
    pack_code = "\n".join(
        line for line in pack_sh.splitlines() if not line.lstrip().startswith("#")
    )
    assert 'git -C "$APP_ROOT" archive HEAD' in pack_code
    assert "docker buildx build" in pack_code
    assert "compose.prebuilt.yaml.tpl" in pack_code
    assert "docker/dockerignore" not in pack_code
    assert "awk" not in pack_code

    # 6) 所有入口统一引用保留空值与空格的远端参数编码器。
    helper = (ROOT / "deploy/remote_args.sh").read_text(encoding="utf-8")
    assert "bash -s --" in helper
    for cmd_file in (ROOT / "deploy").glob("*.command"):
        content = cmd_file.read_text(encoding="utf-8")
        assert ". ./remote_args.sh" in content and '"$(remote_bash ' in content, cmd_file.name

    # 7) factory/run_once.py 动态 origin、--body-file 与容器沙箱门禁
    factory = (ROOT / "scripts/factory/run_once.py").read_text(encoding="utf-8")
    assert "ashllll/qb-nas" not in factory
    assert "--body-file" in factory
    assert "FACTORY_SANDBOX_IMAGE" in factory

    # 8) worktree.sh 动态 origin 与 Windows 兼容
    worktree_sh = (ROOT / "scripts/worktree.sh").read_text(encoding="utf-8")
    assert "ashllll/qb-nas" not in worktree_sh
    assert "remote get-url origin" in worktree_sh

    # 9) P3-5 仓库卫生：废弃跟踪文件已清理，doc/ 已合并入 docs/，.prettierignore 存在
    assert not (ROOT / "doc").exists()
    assert (ROOT / "docs/specs/2026-08-05-fakeip-bench-hardening.md").exists()
    assert not (ROOT / "enable-agent-skills-hooks.ps1").exists()
    assert not (ROOT / "codegraph.json").exists()
    assert not (ROOT / ".claude/settings.json").exists()
    assert (ROOT / ".prettierignore").exists()
