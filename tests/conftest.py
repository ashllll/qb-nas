"""测试环境隔离：绝不读取开发者真实的 .env。

配置在 import 时读取 ENV_FILE，所以必须在任何测试模块导入 magnet_harvester
之前覆盖它。指向一个不存在的文件等价于 CI 的无 .env 环境。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ["ENV_FILE"] = str(Path(__file__).with_name("_no_env_for_tests"))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_auth_rate_limiter():
    """隔离各测试的认证失败限流计数，防止跨用例共享窗口。"""
    from magnet_harvester.utils.auth import reset_auth_rate_limiter

    reset_auth_rate_limiter()
    yield
    reset_auth_rate_limiter()
