import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timezone, UTC
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.agent_control_readiness import (
    backup_evidence_valid,
    check_required_ci,
    evaluate_readiness,
    readiness,
)


BASE = {
    "database": True,
    "migration_head": True,
    "audit_chain": True,
    "audit_event_count": 1,
    "backfill_differences": 0,
    "backfill_source_runs": 1,
    "required_ci": True,
    "backup_drill": True,
    "service_account": True,
    "scheduler_enabled": False,
    "auto_merge_mode": "off",
    "production_enabled": False,
}


def test_public_ci_fallback_requires_nonempty_all_green_current_head(monkeypatch):
    """Without gh auth, all current-head checks must pass; unknown stays blocked."""
    monkeypatch.setattr("scripts.agent_control_readiness.shutil.which", lambda name: None)
    responses = {
        "https://api.github.com/repos/ccvccp/zhuxiang-jiu/pulls/7": {
            "head": {"sha": "a" * 40},
        },
        "https://api.github.com/repos/ccvccp/zhuxiang-jiu/commits/"
        + "a" * 40
        + "/check-runs?per_page=100": {
            "total_count": 2,
            "check_runs": [
                {"status": "completed", "conclusion": "success"},
                {"status": "completed", "conclusion": "neutral"},
            ],
        },
    }

    class Response:
        def __init__(self, document):
            self.document = document

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.document).encode()

    def fake_urlopen(request, timeout):
        assert timeout == 15
        return Response(responses[request.full_url])

    monkeypatch.setattr("scripts.agent_control_readiness.urllib.request.urlopen", fake_urlopen)
    environ = {"AGENT_CONTROL_CI_REPOSITORY": "ccvccp/zhuxiang-jiu", "AGENT_CONTROL_CI_PRS": "7"}
    assert check_required_ci(environ) is True

    responses["https://api.github.com/repos/ccvccp/zhuxiang-jiu/commits/"
              + "a" * 40 + "/check-runs?per_page=100"]["check_runs"][0]["status"] = "in_progress"
    assert check_required_ci(environ) is False

    responses["https://api.github.com/repos/ccvccp/zhuxiang-jiu/commits/"
              + "a" * 40 + "/check-runs?per_page=100"] = {"total_count": 0, "check_runs": []}
    assert check_required_ci(environ) is False


def test_brief_base_happy_path_and_explicit_failures():
    """The simplified Brief fixture must explicitly include production-mandatory facts."""
    assert evaluate_readiness(BASE).ready is True
    for field, value in (
        ("required_ci", False),
        ("audit_chain", False),
        ("backfill_differences", 1),
        ("backup_drill", False),
    ):
        changed = dict(BASE, **{field: value})
        assert evaluate_readiness(changed).ready is False


@pytest.mark.parametrize(
    "field",
    ["database", "migration_head", "audit_chain", "required_ci", "backup_drill"],
)
@pytest.mark.parametrize("value", [None, "unknown", 1])
def test_unknown_or_non_boolean_facts_fail_closed(field, value):
    changed = dict(BASE, **{field: value})
    report = evaluate_readiness(changed)
    assert report.ready is False
    assert field in report.blockers
    assert evaluate_readiness({key: item for key, item in BASE.items() if key != field}).ready is False


@pytest.mark.parametrize(
    "field,blocker",
    [
        ("backfill_source_runs", "backfill_source_empty"),
        ("service_account", "service_account"),
        ("audit_event_count", "audit_event_count"),
    ],
)
def test_production_mandatory_facts_must_be_present(field, blocker):
    changed = {key: item for key, item in BASE.items() if key != field}
    report = evaluate_readiness(changed)
    assert report.ready is False
    assert blocker in report.blockers


@pytest.mark.parametrize(
    "field,value",
    [
        ("scheduler_enabled", True),
        ("scheduler_enabled", None),
        ("auto_merge_mode", "shadow"),
        ("auto_merge_mode", "enforced"),
        ("production_enabled", True),
        ("production_enabled", None),
        ("service_account", False),
        ("service_account", None),
        ("service_account", 1),
        ("service_account", "true"),
        ("backfill_source_runs", 0),
        ("backfill_source_runs", None),
        ("backfill_source_runs", False),
        ("backfill_source_runs", "1"),
        ("backfill_differences", None),
        ("backfill_differences", False),
        ("audit_event_count", 0),
        ("audit_event_count", -1),
        ("audit_event_count", None),
        ("audit_event_count", False),
        ("audit_event_count", "1"),
    ],
)
def test_extended_and_dangerous_facts_fail_closed(field, value):
    assert evaluate_readiness(dict(BASE, **{field: value})).ready is False


def test_valid_audit_chain_with_zero_events_is_contradictory_and_blocked():
    report = evaluate_readiness(dict(BASE, audit_chain=True, audit_event_count=0))
    assert report.ready is False
    assert "audit_event_count" in report.blockers


def test_redis_is_only_a_cache_and_never_substitutes_for_postgresql():
    degraded = dict(BASE, redis_available=False, cache_mode="degraded")
    assert evaluate_readiness(degraded).ready is True
    database_down = dict(degraded, database=False, redis_available=True)
    report = evaluate_readiness(database_down)
    assert report.ready is False
    assert "database" in report.blockers
    assert "redis_available" not in report.blockers


def test_report_is_json_safe_and_never_echoes_secret_fact_values():
    secret = "postgresql+asyncpg://user:READINESS_CANARY@example.invalid/db"
    report = evaluate_readiness(dict(BASE, database_url=secret, token="TOKEN_CANARY"))
    encoded = json.dumps(asdict(report), ensure_ascii=False)
    assert "READINESS_CANARY" not in encoded
    assert "TOKEN_CANARY" not in encoded
    assert "example.invalid" not in encoded


async def test_actual_readiness_missing_facts_fails_closed(tmp_path):
    report = await readiness(
        output_root=tmp_path / "missing-history",
        backup_report=tmp_path / "missing-restore.json",
        database_url="",
        environ={},
        ci_checker=lambda environ: False,
        redis_checker=lambda environ: False,
    )
    assert report.ready is False
    assert {
        "database", "migration_head", "audit_chain", "backfill_differences",
        "backfill_source_empty", "backup_drill", "required_ci", "service_account",
    }.issubset(report.blockers)


async def test_actual_readiness_database_failure_is_sanitized_and_fail_closed(tmp_path):
    secret = "postgresql+asyncpg://agent_control:DB_FAILURE_CANARY@127.0.0.1:51964/agent_control_test"

    class BrokenDatabase:
        def __init__(self, settings):
            pass

        def session(self):
            raise RuntimeError(secret)

        async def dispose(self):
            pass

    async def backfill(output_root, database_url):
        return SimpleNamespace(source_runs=3, differences=("database verification failed",))

    report = await readiness(
        output_root=tmp_path,
        backup_report=tmp_path / "missing.json",
        database_url=secret,
        environ={},
        database_factory=BrokenDatabase,
        backfill_verifier=backfill,
        ci_checker=lambda environ: True,
        redis_checker=lambda environ: True,
    )
    encoded = json.dumps(asdict(report), ensure_ascii=False)
    assert report.ready is False
    assert "database" in report.blockers
    assert "DB_FAILURE_CANARY" not in encoded
    assert secret not in encoded


def make_restore_evidence(tmp_path, database_url):
    payload = b"real custom backup bytes"
    backup = tmp_path / "agent-control.dump"
    backup.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "backup_file": backup.name,
        "sha256": digest,
        "size_bytes": len(payload),
        "format": "custom",
        "source_host": "127.0.0.1",
        "source_port": 51964,
        "source_database": "agent_control_test",
        "source_user": "agent_control",
    }
    manifest_path = tmp_path / "agent-control.dump.manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    report = {
        "status": "passed",
        "backup_file": backup.name,
        "backup_sha256": digest,
        "manifest_file": manifest_path.name,
        "verified_at": datetime.now(UTC).isoformat(),
        "alembic_versions": ["20261129_10"],
        "audit_chain_valid": True,
        "audit_event_count": 2,
        "audit_hash": "a" * 64,
        "run_hash": "b" * 64,
        "artifact_hash": "c" * 64,
        "owner_hash": "d" * 64,
        "privilege_hash": "e" * 64,
        "role_membership_hash": "f" * 64,
        "default_acl_hash": "0" * 64,
        "differences": [],
        "scratch_retained": True,
    }
    report_path = tmp_path / "restore.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    return report_path, backup, manifest_path


def test_restore_evidence_requires_bound_nonempty_verified_backup(tmp_path):
    url = "postgresql+asyncpg://agent_control:secret@127.0.0.1:51964/agent_control_test"
    report_path, backup, _ = make_restore_evidence(tmp_path, url)
    assert backup_evidence_valid(report_path, url) is True
    backup.write_bytes(b"tampered")
    assert backup_evidence_valid(report_path, url) is False
    assert backup_evidence_valid(tmp_path / "unknown.json", url) is False
    assert backup_evidence_valid(report_path, "") is False


def test_restore_evidence_rejects_malformed_dsn_without_leaking(tmp_path):
    url = "postgresql+asyncpg://agent_control:secret@127.0.0.1:51964/agent_control_test"
    report_path, _, _ = make_restore_evidence(tmp_path, url)
    malformed = "MALFORMED_DSN_CANARY"
    assert backup_evidence_valid(report_path, malformed) is False


def test_restore_evidence_rejects_failed_empty_or_unrelated_results(tmp_path):
    url = "postgresql+asyncpg://agent_control:secret@127.0.0.1:51964/agent_control_test"
    report_path, _, manifest_path = make_restore_evidence(tmp_path, url)
    document = json.loads(report_path.read_text(encoding="utf-8"))
    for key, value in (
        ("status", "blocked"),
        ("audit_chain_valid", False),
        ("audit_event_count", 0),
        ("differences", ["run_hash differs"]),
        ("alembic_versions", ["20261129_06"]),
        ("scratch_retained", False),
    ):
        changed = dict(document, **{key: value})
        report_path.write_text(json.dumps(changed), encoding="utf-8")
        assert backup_evidence_valid(report_path, url) is False
    report_path.write_text(json.dumps(document), encoding="utf-8")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["source_database"] = "unrelated"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert backup_evidence_valid(report_path, url) is False


def test_startup_cannot_enable_scheduler_when_control_plane_is_disabled(monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_SCHEDULER_ENABLED", "true")
    from agent_control.config import ControlSettings
    assert ControlSettings.from_env().scheduler_enabled is False


def test_runbook_contains_independent_gates_and_fail_closed_operations():
    root = Path(__file__).resolve().parents[3]
    text = (root / "docs" / "agent-control-rollout-runbook.md").read_text(encoding="utf-8")
    for phrase in (
        "shadow", "单 worker", "标签", "用户指定隔离仓库", "dry-run", "逐次真实部署",
        "Redis", "PostgreSQL", "fail closed", "备份恢复", "代码回滚不删表",
        "紧急停止", "恢复对账", "退出码", "历史差异", "MFA", "真实部署未执行",
    ):
        assert phrase in text
    gate_headings = (
        "## 3. 门禁一：shadow", "## 4. 门禁二：单 worker", "## 5. 门禁三：标签",
        "## 6. 门禁四：用户指定隔离仓库", "## 7. 门禁五：dry-run", "## 8. 门禁六：用户逐次真实部署",
    )
    positions = [text.index(item) for item in gate_headings]
    assert positions == sorted(positions)


def test_compose_keeps_postgres_profile_safe_defaults_and_no_test_secret():
    root = Path(__file__).resolve().parents[4]
    text = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'profiles: ["agent-control"]' in text
    assert "AGENT_CONTROL_ENABLED=${AGENT_CONTROL_ENABLED:-false}" in text
    assert "AGENT_SCHEDULER_ENABLED=${AGENT_SCHEDULER_ENABLED:-false}" in text
    assert "AGENT_PRODUCTION_EXECUTION_ENABLED=${AGENT_PRODUCTION_EXECUTION_ENABLED:-false}" in text
    assert "agent_control_test_only" not in text
    assert "postgresql+asyncpg://agent_control:agent_control" not in text


async def test_service_account_nested_broad_role_inheritance_is_blocked(db):
    from uuid import uuid4

    from sqlalchemy import text

    from scripts.agent_control_readiness import _service_account_valid

    suffix = uuid4().hex
    member = "readiness_member_" + suffix
    intermediate = "readiness_middle_" + suffix
    created = []
    try:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            for role in (member, intermediate):
                await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
                created.append(role)
            await session.execute(text(f'GRANT "{intermediate}" TO "{member}"'))
            assert await _service_account_valid(session, member) is True
            for broad_role in ("pg_read_all_data", "pg_write_all_data", "pg_monitor"):
                await session.execute(text(f'GRANT {broad_role} TO "{intermediate}"'))
                assert await _service_account_valid(session, member) is False, broad_role
                await session.execute(text(f'REVOKE {broad_role} FROM "{intermediate}"'))
            assert await _service_account_valid(session, member) is True
    finally:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            if created:
                roles = ",".join(f'"{role}"' for role in created)
                await session.execute(text(f"DROP OWNED BY {roles}"))
            for role in reversed(created):
                await session.execute(text(f'DROP ROLE IF EXISTS "{role}"'))


async def test_service_account_object_privileges_are_limited_to_allowlist(db):
    from uuid import uuid4

    from sqlalchemy import text

    from scripts.agent_control_readiness import _service_account_valid

    suffix = uuid4().hex
    role = "readiness_objects_" + suffix
    forbidden_table = "readiness_forbidden_" + suffix
    role_created = False
    table_created = False
    try:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            role_created = True
            await session.execute(text(f'CREATE TABLE "{forbidden_table}"(id integer)'))
            table_created = True
            assert await _service_account_valid(session, role) is True

            await session.execute(text(f'GRANT SELECT ON runs TO "{role}"'))
            assert await _service_account_valid(session, role) is True
            await session.execute(text(f'GRANT SELECT ON alembic_version TO "{role}"'))
            assert await _service_account_valid(session, role) is True

            await session.execute(text(f'GRANT UPDATE ON audit_events TO "{role}"'))
            assert await _service_account_valid(session, role) is False
            await session.execute(text(f'REVOKE UPDATE ON audit_events FROM "{role}"'))
            assert await _service_account_valid(session, role) is True

            await session.execute(text(f'GRANT SELECT ON "{forbidden_table}" TO "{role}"'))
            assert await _service_account_valid(session, role) is False
    finally:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            role_exists = (await session.execute(text(
                "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:role)"
            ), {"role": role})).scalar_one()
            if role_created and role_exists:
                await session.execute(text(f'DROP OWNED BY "{role}"'))
                await session.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
            table_exists = (await session.execute(text(
                "SELECT to_regclass(:table_name) IS NOT NULL"
            ), {"table_name": forbidden_table})).scalar_one()
            if table_created and table_exists:
                await session.execute(text(f'DROP TABLE IF EXISTS "{forbidden_table}"'))


async def test_service_account_audit_column_update_is_blocked(db):
    from uuid import uuid4

    from sqlalchemy import text

    from scripts.agent_control_readiness import _service_account_valid

    role = "readiness_audit_column_" + uuid4().hex
    role_created = False
    try:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            role_created = True
            assert await _service_account_valid(session, role) is True
            await session.execute(text(f'GRANT UPDATE(reason) ON audit_events TO "{role}"'))
            assert await _service_account_valid(session, role) is False
    finally:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            role_exists = (await session.execute(text(
                "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:role)"
            ), {"role": role})).scalar_one()
            if role_created and role_exists:
                await session.execute(text(f'DROP OWNED BY "{role}"'))
                await session.execute(text(f'DROP ROLE IF EXISTS "{role}"'))


async def test_service_account_unexpected_column_select_is_blocked(db):
    from uuid import uuid4

    from sqlalchemy import text

    from scripts.agent_control_readiness import _service_account_valid

    suffix = uuid4().hex
    role = "readiness_column_objects_" + suffix
    forbidden_table = "readiness_column_forbidden_" + suffix
    role_created = False
    table_created = False
    try:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            role_created = True
            await session.execute(text(f'CREATE TABLE "{forbidden_table}"(id integer)'))
            table_created = True
            assert await _service_account_valid(session, role) is True
            await session.execute(text(f'GRANT SELECT(id) ON "{forbidden_table}" TO "{role}"'))
            assert await _service_account_valid(session, role) is False
    finally:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            role_exists = (await session.execute(text(
                "SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname=:role)"
            ), {"role": role})).scalar_one()
            if role_created and role_exists:
                await session.execute(text(f'DROP OWNED BY "{role}"'))
                await session.execute(text(f'DROP ROLE IF EXISTS "{role}"'))
            table_exists = (await session.execute(text(
                "SELECT to_regclass(:table_name) IS NOT NULL"
            ), {"table_name": forbidden_table})).scalar_one()
            if table_created and table_exists:
                await session.execute(text(f'DROP TABLE IF EXISTS "{forbidden_table}"'))
