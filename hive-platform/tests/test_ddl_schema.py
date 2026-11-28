"""DDL 离线校验: 11 张表、关键列、pgvector 扩展、无非法语法(不连库)。"""
from __future__ import annotations

from pathlib import Path

SQL_DIR = Path(__file__).resolve().parents[1] / "sql"
SQL_PATH = SQL_DIR / "001_init.sql"
SQL_002 = SQL_DIR / "002_add_acceptance.sql"

TABLES = (
    "contract",
    "task_trace",
    "llm_call",
    "blackboard",
    "review_candidate",
    "review_finding",
    "review_metric",
    "sop_entry",
    "model_version",
    "router_dataset",
    "finetune_corpus",
)

KEY_TOKENS = (
    "CREATE EXTENSION IF NOT EXISTS vector",
    "signed_at",
    "schema_version",
    "output_ref",
    "cache_hit_token",
    "candidate_fingerprint",
    "meta_check_state",
    "evidence_gap",
    "stale_flag",
    "gray_stage",
    "rollback_reason",
    "vector(1024)",
    "hive:blackboard",
    "uq_review_candidate_fp",
)


def _sql() -> str:
    return SQL_PATH.read_text(encoding="utf-8")


def test_all_tables_declared():
    sql = _sql()
    for table in TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql, table


def test_key_columns_present():
    sql = _sql()
    for token in KEY_TOKENS:
        assert token in sql, token


def test_ddl_is_idempotent_and_has_no_bad_syntax():
    sql = _sql()
    assert "CREATE COMMENT" not in sql
    assert sql.count("CREATE TABLE IF NOT EXISTS") == len(TABLES)


def test_contract_fk_restrict_delete():
    """契约是审计根: 被 task_trace 引用时不允许联级删除。"""
    sql = _sql()
    assert "REFERENCES contract (contract_id) ON DELETE RESTRICT" in sql


def test_migration_002_declares_acceptance_and_idempotency():
    """002 迁移补齐 repository.save / claim_idempotency 依赖的两张表。"""
    sql = SQL_002.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS acceptance" in sql
    assert "CREATE TABLE IF NOT EXISTS idempotency" in sql
    assert "uq_idempotency_tenant_key" in sql
    assert "UNIQUE INDEX" in sql
    assert sql.count("CREATE TABLE IF NOT EXISTS") == 2
    for column in ("verdict", "must_ok", "verification_ok", "needs_human", "should_score", "payload"):
        assert column in sql, column
    assert "idem_key" in sql
    assert "idx_acceptance_contract" in sql
