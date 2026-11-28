# -*- coding: utf-8 -*-
"""运行期配置(第 59 章表 59-1 网络与端口 + 第 68 章 TLS)。

纪律(安全硬规则第 2 条): 密钥、密码、DSN 一律只从环境变量读,
源码里不出现任何默认值; 关键项缺失时 fail-closed 抛 ConfigError,
不允许"带默认值悄悄启动"。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})

# 表 59-1: MCP Server 只监听内网, 由 nginx 443 反代, 不直接暴露公网
DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8100

SECRET_ENV = "HIVE_CONTRACT_SECRET"
PG_DSN_ENV = "HIVE_PG_DSN"
REDIS_ENV = "HIVE_REDIS_URL"
ARTIFACT_ENV = "HIVE_ARTIFACT_ROOT"
# 表 56-1 双入口鉴权: 入口 A 用 Bearer 令牌, 入口 B 用 HMAC 共享密钥
CN_TOKEN_ENV = "HIVE_CN_TOKEN"
SITE_SECRET_ENV = "HIVE_SITE_SECRET"
DOCS_ENV = "HIVE_DOCS_ROOT"


class ConfigError(RuntimeError):
    """配置缺失或不合法; 启动期直接失败, 不带病运行。"""


def _env(name: str, default: str | None = None, *, required: bool = False) -> str | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        if required:
            raise ConfigError(f"缺少必需环境变量 {name}")
        return default
    return raw


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = _env(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} 必须是整数") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} 不得小于 {minimum}")
    return value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.lower() in TRUTHY


@dataclass(frozen=True)
class Settings:
    """一次进程内只加载一份; 由 server 启动时调用 from_env()。"""

    env: str = "dev"
    mcp_host: str = DEFAULT_MCP_HOST
    mcp_port: int = DEFAULT_MCP_PORT
    redis_url: str = "redis://127.0.0.1:6379/0"
    pg_dsn: str = ""
    artifact_root: str = ""
    # 第 57 章 /v1/arch/query 的文档根(方案文档目录), 未配置时该端点 503
    docs_root: str = ""
    callback_timeout_s: int = 10
    # 第 65 章: 单任务绝对闸门(与契约比例熔断叠加生效, 先到先断)
    absolute_token_cap: int = 900_000
    absolute_calls_cap: int = 80
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            env=_env("HIVE_ENV", "dev") or "dev",
            mcp_host=_env("HIVE_MCP_HOST", DEFAULT_MCP_HOST) or DEFAULT_MCP_HOST,
            mcp_port=_env_int("HIVE_MCP_PORT", DEFAULT_MCP_PORT, minimum=1),
            redis_url=_env(REDIS_ENV, "redis://127.0.0.1:6379/0") or "redis://127.0.0.1:6379/0",
            pg_dsn=_env(PG_DSN_ENV, "") or "",
            artifact_root=_env(ARTIFACT_ENV, "") or "",
            docs_root=_env(DOCS_ENV, "") or "",
            callback_timeout_s=_env_int("HIVE_CALLBACK_TIMEOUT", 10, minimum=1),
            absolute_token_cap=_env_int("HIVE_TOKEN_CAP", 900_000, minimum=1),
            absolute_calls_cap=_env_int("HIVE_CALLS_CAP", 80, minimum=1),
            log_level=(_env("HIVE_LOG_LEVEL", "INFO") or "INFO").upper(),
        )

    # ------------------------------------------------------------ 按需取用
    @property
    def is_prod(self) -> bool:
        return self.env.lower() in {"prod", "production"}

    def secret(self) -> str:
        """契约签名密钥; 缺失即拒绝服务(不生成临时密钥蒙混)。"""
        value = _env(SECRET_ENV)
        if not value:
            raise ConfigError(f"缺少契约签名密钥 {SECRET_ENV}")
        return value

    def require_pg(self) -> str:
        if not self.pg_dsn:
            raise ConfigError(f"缺少 {PG_DSN_ENV}, 无法持久化契约与验收记录")
        return self.pg_dsn

    def require_artifact_root(self) -> Path:
        if not self.artifact_root:
            raise ConfigError(f"缺少 {ARTIFACT_ENV}, 证据核验无从定位文件")
        root = Path(self.artifact_root).expanduser().resolve()
        if not root.is_dir():
            raise ConfigError(f"{ARTIFACT_ENV} 指向的目录不存在: {root}")
        return root

    # ------------------------------------------------------------ 表 56-1 双入口
    def cn_token(self) -> str:
        """入口 A(TRAE CN) Bearer 令牌; 缺失即拒绝入口 A, 不放行。"""
        value = _env(CN_TOKEN_ENV)
        if not value:
            raise ConfigError(f"缺少入口 A 令牌 {CN_TOKEN_ENV}")
        return value

    def site_secret(self) -> str:
        """入口 B(站点后端) HMAC 共享密钥; 缺失即拒绝入口 B, 不放行。"""
        value = _env(SITE_SECRET_ENV)
        if not value:
            raise ConfigError(f"缺少入口 B 共享密钥 {SITE_SECRET_ENV}")
        return value

    def require_docs_root(self) -> Path:
        """第 57 章架构问答的文档根; 未配置或不存在时 /v1/arch/query 直接 503。"""
        if not self.docs_root:
            raise ConfigError(f"缺少 {DOCS_ENV}, 架构问答无检索语料")
        root = Path(self.docs_root).expanduser().resolve()
        if not root.is_dir():
            raise ConfigError(f"{DOCS_ENV} 指向的目录不存在: {root}")
        return root

    def public_dict(self) -> dict[str, object]:
        """健康检查对外形态: 绝不回显 DSN / 密钥 / 本地绝对路径。"""
        return {
            "env": self.env,
            "mcp_port": self.mcp_port,
            "token_cap": self.absolute_token_cap,
            "calls_cap": self.absolute_calls_cap,
        }


def load() -> Settings:
    """便捷入口; 不做全局缓存, 便于测试逐例改环境变量。"""
    return Settings.from_env()


def mask_secret(value: str, *, keep: int = 4) -> str:
    """日志脱敏(安全硬规则: 密钥写日志前必须掩码)。"""
    text = str(value or "")
    if len(text) <= keep:
        return "*" * len(text)
    return text[:keep] + "*" * (len(text) - keep)
