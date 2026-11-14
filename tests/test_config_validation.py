"""Configuration security validation."""

import pytest
from pydantic import ValidationError

from magnet_harvester.config import Settings


def test_auth_mode_normalizes_case_and_whitespace():
    assert Settings(AUTH_MODE="  STRICT ").AUTH_MODE == "strict"
    assert Settings(AUTH_MODE="Trusted").AUTH_MODE == "trusted"


def test_auth_mode_rejects_unknown_value_at_startup():
    """拼错的 AUTH_MODE 必须启动失败，不能悄悄退回 trusted 放行写。"""
    with pytest.raises(ValidationError, match="AUTH_MODE"):
        Settings(AUTH_MODE="stric")


def test_security_posture_allows_loopback_without_api_key():
    settings = Settings(SERVICE_HOST="127.0.0.1", API_KEY="")
    settings.validate_security_posture()


def test_security_posture_trusted_mode_allows_lan_writes_without_key():
    """N23 默认：trusted 模式不再因「非 loopback + 无 key」拒绝启动。

    信任边界交给端口绑定 + Host/Origin 防护；这是用户定下的正式档口径，
    升级必须不改生产配置就生效。
    """
    settings = Settings(
        SERVICE_HOST="0.0.0.0",
        API_KEY="",
        ALLOW_INSECURE_WRITE_API=False,
        AUTH_MODE="trusted",
    )

    settings.validate_security_posture()


def test_security_posture_strict_mode_rejects_exposed_unauthenticated_writes():
    """显式切到 strict（未来外网）时，Keep 住原来的保守逻辑：没 key 不许对外。"""
    settings = Settings(
        SERVICE_HOST="0.0.0.0",
        API_KEY="",
        ALLOW_INSECURE_WRITE_API=False,
        AUTH_MODE="strict",
    )

    with pytest.raises(RuntimeError, match="Refusing"):
        settings.validate_security_posture()


def test_security_posture_allows_authenticated_network_listener():
    settings = Settings(SERVICE_HOST="0.0.0.0", API_KEY="strong-random-key")
    settings.validate_security_posture()


def test_security_posture_allows_explicit_insecure_development_override():
    settings = Settings(
        SERVICE_HOST="0.0.0.0",
        API_KEY="",
        ALLOW_INSECURE_WRITE_API=True,
    )
    settings.validate_security_posture()
