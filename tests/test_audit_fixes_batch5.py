"""Batch 5 审计修复回归测试：Factory 沙箱门禁、部署脚本、lib_env、Docker 与 CI。"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Deploy-1: Factory 沙箱隔离与受保护路径 ──────────────────


def test_factory_forbids_hooks_scripts_deploy_tests_and_package_manifests():
    """P0: 代理不得修改 .husky/scripts/deploy/tests/package.json 等门禁与宿主执行入口。"""
    mod = _load_module("factory_run_once", "scripts/factory/run_once.py")

    for forbidden in (
        ".husky/pre-commit",
        "scripts/preflight.sh",
        "scripts/run-python.cjs",
        "deploy/install.sh",
        "tests/conftest.py",
        "package.json",
        "package-lock.json",
        "pyproject.toml",
        "uv.lock",
        "requirements.txt",
        ".github/workflows/gates.yml",
    ):
        matched = forbidden in mod.FORBIDDEN_EXACT or any(
            forbidden == p or forbidden.startswith(p) for p in mod.FORBIDDEN_PREFIXES
        )
        assert matched, f"必须拦截受保护路径: {forbidden}"


def test_factory_run_gates_uses_sandbox_when_image_configured(monkeypatch, tmp_path):
    """P0: 配置 FACTORY_SANDBOX_IMAGE 时，npm run check 在 --network=none 容器内执行而非宿主机。"""
    mod = _load_module("factory_run_once_sandbox", "scripts/factory/run_once.py")
    monkeypatch.setattr(mod, "SANDBOX_IMAGE", "qb-nas-sandbox:test")

    recorded: list[list[str]] = []

    def fake_run(cmd, *, cwd=None, timeout=300, check=True):
        recorded.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(mod, "run", fake_run)
    mod._run_gates(tmp_path, timeout=120)

    assert len(recorded) == 1
    cmd = recorded[0]
    assert cmd[0:3] == ["docker", "run", "--rm"]
    assert "--network=none" in cmd
    assert "--security-opt=no-new-privileges:true" in cmd
    assert "qb-nas-sandbox:test" in cmd
    assert cmd[-3:] == ["npm", "run", "check"]

    source = (ROOT / "scripts/factory/run_once.py").read_text(encoding="utf-8")
    assert '"--no-verify"' in source
    assert r"(?m)^VERDICT:\s*FAIL\s*$" in source
    assert r"(?m)^VERDICT:\s*PASS\s*$" in source


# ── Deploy-14: lib_env.py 引号锚定与 Compose $ 转义 ─────────


def test_lib_env_anchored_quotes_and_render_compose_dollar_escaping():
    """P2: 未闭合/尾随字符的引号按字面处理；render-compose 仅转义替换值里的 $ 为 $$。"""
    lib_env = _load_module("deploy_lib_env_batch5", "deploy/lib_env.py")

    # 合法单/双引号与行尾注释正常剥离（含无空格紧贴注释）
    assert lib_env.decode_dotenv_value("'hello' # trailing") == "hello"
    assert lib_env.decode_dotenv_value('"world"   # note') == "world"
    assert lib_env.decode_dotenv_value("'hello'#nospace") == "hello"
    assert lib_env.decode_dotenv_value('"world"#nospace') == "world"
    # 引号后紧跟非注释字符时绝不截断丢弃尾部
    assert lib_env.decode_dotenv_value("'bar'baz") == "'bar'baz"
    assert lib_env.decode_dotenv_value('"bar"baz') == '"bar"baz'

    # Compose 模板已有 $$ 不二次翻倍，仅对替换值里的 $ 转义为 $$
    tpl = 'env: "$${PYPI_INDEX:-default}"\npath: "@@PREFIX@@"\n'
    rendered = lib_env.render_template(tpl, {"PREFIX": "/vol3/dir$1"}, escape_dollars=True)
    assert rendered == 'env: "$${PYPI_INDEX:-default}"\npath: "/vol3/dir$$1"\n'


# ── Deploy-2 / Deploy-3 / Deploy-7 / Deploy-17 / Deploy-18 ──


def test_verify_sh_accepts_both_trusted_and_strict_api_auth_payloads():
    """P1: verify.sh 的 /api/auth 断言兼容默认 trusted (not_required) 与 strict (valid)。"""
    verify_sh = (ROOT / "deploy/verify.sh").read_text(encoding="utf-8")
    match = re.search(r"python3 -c '([^']+)'", verify_sh)
    assert match is not None
    snippet = match.group(1)

    for payload, expected_rc in (
        ({"mode": "trusted", "write": True, "key": "not_required"}, 0),
        ({"mode": "trusted", "write": True, "key": "valid"}, 0),
        ({"mode": "strict", "write": True, "key": "valid"}, 0),
        ({"mode": "strict", "write": False, "key": "invalid"}, 1),
        ({"mode": "trusted", "write": False, "key": "not_required"}, 1),
    ):
        proc = subprocess.run(
            ["python", "-c", snippet],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
        )
        # 在未设系统 python 时回退当前解释器
        if proc.returncode not in (0, 1):
            import sys

            proc = subprocess.run(
                [sys.executable, "-c", snippet],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                check=False,
            )
        assert proc.returncode == expected_rc, f"payload={payload}, rc={proc.returncode}"


def test_ci_docker_nobuild_and_deploy_hardening_invariants():
    """P1/P2: 验证 gates.yml 最小权限与锁定检查、compose.nobuild 指纹刷新、Dockerfile /app/data、无 .env.test。"""
    gates_yml = (ROOT / ".github/workflows/gates.yml").read_text(encoding="utf-8")
    assert "packages: write" not in gates_yml
    assert "git diff --exit-code requirements.txt" in gates_yml
    assert "pip-audit==" in gates_yml
    assert "deploy/*.command" in gates_yml
    assert ".husky/pre-commit" in gates_yml
    assert "run.py scripts deploy/lib_env.py" in gates_yml

    nobuild = (ROOT / "deploy/docker/compose.nobuild.yaml").read_text(encoding="utf-8")
    assert "sha256sum /app/requirements.txt" in nobuild
    assert "PATH: /venv/bin:" in nobuild

    dockerfile = (ROOT / "deploy/docker/Dockerfile").read_text(encoding="utf-8")
    assert "mkdir -p /app/data" in dockerfile
    assert "chown 1000:1001 /app/data" in dockerfile

    install_sh = (ROOT / "deploy/install.sh").read_text(encoding="utf-8")
    assert "PYPI_INDEX_SET=1" in install_sh
    assert "archive_legacy_envs" in install_sh
    assert '"$PREFIX/api-key.txt"' in install_sh.split("LIVE=(", 1)[1].split(")", 1)[0]
    assert "key" in install_sh.split("NAMES=(", 1)[1].split(")", 1)[0].split()
    assert "^198\\.1[89]\\." in install_sh
    assert 'lib_env.py" render-compose' in install_sh

    uninstall_sh = (ROOT / "deploy/uninstall.sh").read_text(encoding="utf-8")
    assert "compose.nobuild.yaml" in uninstall_sh

    install_cmd = (ROOT / "deploy/安装.command").read_text(encoding="utf-8")
    assert "echo unknown" not in install_cmd
    assert 'if [ -n "$commit" ]; then' in install_cmd

    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "deploy/导入包/" in gitignore
    assert not (ROOT / ".env.test").exists()
