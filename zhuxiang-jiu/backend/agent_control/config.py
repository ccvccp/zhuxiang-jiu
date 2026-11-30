import os
from dataclasses import dataclass


def _flag(name: str) -> bool:
    return os.environ.get(name, "false").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ControlSettings:
    enabled: bool
    scheduler_enabled: bool
    database_url: str
    lease_seconds: int = 60
    worker_enabled: bool = False
    notifications_enabled: bool = False
    merge_reconciler_enabled: bool = False
    deployment_consumer_enabled: bool = False
    auto_merge_mode: str = "off"
    production_execution_enabled: bool = False

    @classmethod
    def from_env(cls) -> "ControlSettings":
        enabled = _flag("AGENT_CONTROL_ENABLED")
        url = os.environ.get("AGENT_CONTROL_DATABASE_URL", "").strip()
        if enabled and not url.startswith("postgresql+asyncpg://"):
            raise ValueError("AGENT_CONTROL_DATABASE_URL must use postgresql+asyncpg")
        lease_seconds = int(os.environ.get("AGENT_CONTROL_LEASE_SECONDS", "60"))
        if lease_seconds < 15:
            raise ValueError("AGENT_CONTROL_LEASE_SECONDS must be at least 15")
        auto_merge_mode = os.environ.get("AGENT_AUTO_MERGE_MODE", "off").strip().lower()
        if auto_merge_mode not in {"off", "shadow", "enforced"}:
            raise ValueError("AGENT_AUTO_MERGE_MODE must be off, shadow, or enforced")
        return cls(
            enabled=enabled,
            scheduler_enabled=enabled and _flag("AGENT_SCHEDULER_ENABLED"),
            database_url=url,
            lease_seconds=lease_seconds,
            worker_enabled=enabled and _flag("AGENT_WORKER_ENABLED"),
            notifications_enabled=enabled and _flag("AGENT_NOTIFICATIONS_ENABLED"),
            merge_reconciler_enabled=enabled and _flag("AGENT_MERGE_RECONCILER_ENABLED"),
            deployment_consumer_enabled=enabled and _flag("AGENT_DEPLOYMENT_CONSUMER_ENABLED"),
            auto_merge_mode=auto_merge_mode,
            production_execution_enabled=enabled and _flag("AGENT_PRODUCTION_EXECUTION_ENABLED"),
        )
