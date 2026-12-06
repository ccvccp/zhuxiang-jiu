"""配置加载：统一从环境变量 / .env 读取，禁止任何硬编码凭据。"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _s(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _i(key: str, default: int) -> int:
    try:
        return int(_s(key) or default)
    except ValueError:
        return default


def _f(key: str, default: float) -> float:
    try:
        return float(_s(key) or default)
    except ValueError:
        return default


class Config:
    # 业务库（只读）
    PG_BUSY_HOST = _s("PG_BUSY_HOST", "127.0.0.1")
    PG_BUSY_PORT = _i("PG_BUSY_PORT", 5432)
    PG_BUSY_DB = _s("PG_BUSY_DB", "zhuxiang_db")
    PG_BUSY_USER = _s("PG_BUSY_USER", "postgres")
    PG_BUSY_PASS = _s("PG_BUSY_PASS")
    # 运维库
    PG_OPS_HOST = _s("PG_OPS_HOST", "127.0.0.1")
    PG_OPS_PORT = _i("PG_OPS_PORT", 5432)
    PG_OPS_DB = _s("PG_OPS_DB", "pg_agent_ops")
    PG_OPS_USER = _s("PG_OPS_USER", "postgres")
    PG_OPS_PASS = _s("PG_OPS_PASS")
    # 模型（可选）
    OPENAI_API_KEY = _s("OPENAI_API_KEY")
    OPENAI_BASE_URL = _s("OPENAI_BASE_URL")
    OPENAI_MODEL = _s("OPENAI_MODEL")
    OPENAI_EMBEDDING_MODEL = _s("OPENAI_EMBEDDING_MODEL")
    # 通知
    NOTIFY_LISTEN_HOST = _s("NOTIFY_LISTEN_HOST", "127.0.0.1")
    NOTIFY_LISTEN_PORT = _i("NOTIFY_LISTEN_PORT", 8082)
    NOTIFY_API_TOKEN = _s("NOTIFY_API_TOKEN")
    NOTIFY_BASE_URL = _s("NOTIFY_BASE_URL", "http://127.0.0.1:8082")
    DING_OFFICIAL_WEBHOOK = _s("DING_OFFICIAL_WEBHOOK")
    DING_OFFICIAL_SECRET = _s("DING_OFFICIAL_SECRET")
    NOTIFY_MAX_RETRY = _i("NOTIFY_MAX_RETRY", 3)
    # 邮件（可选）
    SMTP_SERVER = _s("SMTP_SERVER")
    SMTP_PORT = _i("SMTP_PORT", 465)
    SMTP_USER = _s("SMTP_USER")
    SMTP_PASS = _s("SMTP_PASS")
    SMTP_RECEIVER = _s("SMTP_RECEIVER")
    # 调度
    COLLECT_INTERVAL_SEC = _i("COLLECT_INTERVAL_SEC", 60)
    SLOW_SQL_INTERVAL_SEC = _i("SLOW_SQL_INTERVAL_SEC", 300)
    ANALYST_INTERVAL_SEC = _i("ANALYST_INTERVAL_SEC", 300)
    REPORT_CRON_HOUR = _i("REPORT_CRON_HOUR", 2)
    REPORT_CRON_MIN = _i("REPORT_CRON_MIN", 0)
    # 策略
    POLICY_UTC_OFFSET_HOURS = _i("POLICY_UTC_OFFSET_HOURS", 8)
    L1_CONFIDENCE_MIN = _i("L1_CONFIDENCE_MIN", 70)
    L2_CONFIDENCE_MIN = _i("L2_CONFIDENCE_MIN", 80)
    PEAK_HOUR_START = _i("PEAK_HOUR_START", 20)
    PEAK_HOUR_END = _i("PEAK_HOUR_END", 23)
    MAINTAIN_HOUR_START = _i("MAINTAIN_HOUR_START", 2)
    MAINTAIN_HOUR_END = _i("MAINTAIN_HOUR_END", 4)
    MAX_CONSEC_FAIL = _i("MAX_CONSEC_FAIL", 2)
    CIRCUIT_WINDOW_MIN = _i("CIRCUIT_WINDOW_MIN", 60)
    # 资源与保留
    CPU_HEAVY_LIMIT = _f("CPU_HEAVY_LIMIT", 85.0)
    MEM_HEAVY_LIMIT = _f("MEM_HEAVY_LIMIT", 90.0)
    AUDIT_RETENTION_DAYS = _i("AUDIT_RETENTION_DAYS", 90)
    KNOWLEDGE_MAX_ROWS = _i("KNOWLEDGE_MAX_ROWS", 1000)
    KNOWLEDGE_TOP_K = min(_i("KNOWLEDGE_TOP_K", 4), 4)
    SLOW_SQL_MEAN_MS = _f("SLOW_SQL_MEAN_MS", 500.0)
    # 目录
    PG_AGENT_HOME = _s("PG_AGENT_HOME", str(BASE_DIR))
    PG_LOG_DIR = _s("PG_LOG_DIR", r"E:\PostgreSQL\18\Data\log")
    PG_BACKUP_DIR = _s("PG_BACKUP_DIR", r"E:\pg_backup")

    @classmethod
    def llm_enabled(cls) -> bool:
        return bool(cls.OPENAI_API_KEY and cls.OPENAI_BASE_URL and cls.OPENAI_MODEL)

    @classmethod
    def embedding_enabled(cls) -> bool:
        return bool(cls.OPENAI_API_KEY and cls.OPENAI_BASE_URL and cls.OPENAI_EMBEDDING_MODEL)


CFG = Config()