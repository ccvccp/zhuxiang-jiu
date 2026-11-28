# -*- coding: utf-8 -*-
"""第 59 章配置层: 环境变量解析 / 缺失即失败 / 健康检查不回显敏感项。"""
from __future__ import annotations

import pytest

from hive import settings
from hive.settings import ConfigError, Settings, load, mask_secret


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每个用例从干净环境起跑, 避免外部变量影响断言。"""
    for name in (
        "HIVE_ENV",
        "HIVE_MCP_HOST",
        "HIVE_MCP_PORT",
        "HIVE_REDIS_URL",
        "HIVE_PG_DSN",
        "HIVE_ARTIFACT_ROOT",
        "HIVE_CALLBACK_TIMEOUT",
        "HIVE_TOKEN_CAP",
        "HIVE_CALLS_CAP",
        "HIVE_LOG_LEVEL",
        "HIVE_CONTRACT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_defaults_point_to_loopback():
    cfg = load()
    assert cfg.mcp_host == "127.0.0.1"
    assert cfg.mcp_port == 8100
    assert cfg.absolute_token_cap == 900_000
    assert cfg.absolute_calls_cap == 80
    assert cfg.is_prod is False


def test_env_overrides_are_applied(_clean_env):
    _clean_env.setenv("HIVE_ENV", "prod")
    _clean_env.setenv("HIVE_MCP_PORT", "8200")
    _clean_env.setenv("HIVE_TOKEN_CAP", "1200")
    _clean_env.setenv("HIVE_LOG_LEVEL", "debug")
    cfg = load()
    assert cfg.is_prod is True
    assert cfg.mcp_port == 8200
    assert cfg.absolute_token_cap == 1200
    assert cfg.log_level == "DEBUG"


def test_non_integer_port_fails_closed(_clean_env):
    _clean_env.setenv("HIVE_MCP_PORT", "http")
    with pytest.raises(ConfigError):
        load()


def test_out_of_range_port_fails_closed(_clean_env):
    _clean_env.setenv("HIVE_MCP_PORT", "0")
    with pytest.raises(ConfigError):
        load()


def test_missing_secret_fails_closed():
    with pytest.raises(ConfigError):
        Settings().secret()


def test_secret_read_from_env(_clean_env):
    _clean_env.setenv("HIVE_CONTRACT_SECRET", "s3cr3t-value")
    assert load().secret() == "s3cr3t-value"


def test_missing_pg_dsn_fails_closed():
    with pytest.raises(ConfigError):
        Settings().require_pg()


def test_artifact_root_must_exist(tmp_path):
    missing = Settings(artifact_root=str(tmp_path / "nope"))
    with pytest.raises(ConfigError):
        missing.require_artifact_root()

    present = Settings(artifact_root=str(tmp_path))
    assert present.require_artifact_root() == tmp_path.resolve()


def test_public_dict_hides_sensitive_fields():
    cfg = Settings(env="prod", pg_dsn="postgresql://u:p@db/x", artifact_root="/srv/evidence")
    shown = cfg.public_dict()
    assert set(shown) == {"env", "mcp_port", "token_cap", "calls_cap"}
    assert "postgresql" not in str(shown)
    assert "/srv/evidence" not in str(shown)


def test_mask_secret():
    assert mask_secret("abcdefgh") == "abcd****"
    assert mask_secret("abc") == "***"
    assert mask_secret("") == ""
    assert settings.DEFAULT_MCP_PORT == 8100
