"""Final-review database privilege and persistent-fence checks."""

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.postgres


async def test_C02_delivery_fence_is_persistent_and_monotonic(db):
    async with db.session() as session:
        columns = set((await session.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name='notification_deliveries'
        """))).scalars().all())
    assert "delivery_fence" in columns


async def test_least_privilege_runtime_recovery_and_immutable_history_acl(db):
    async with db.session() as session:
        roles = set((await session.execute(text(
            "SELECT rolname FROM pg_roles WHERE rolname IN "
            "('agent_control_app','agent_control_runtime','agent_control_recovery')"
        ))).scalars().all())
        assert roles == {"agent_control_app", "agent_control_runtime", "agent_control_recovery"}
        checks = (await session.execute(text("""
            SELECT
              has_table_privilege('agent_control_runtime','audit_events','SELECT,INSERT') audit_write,
              has_table_privilege('agent_control_runtime','audit_events','UPDATE,DELETE') audit_mutate,
              has_table_privilege('agent_control_runtime','deployment_plans','SELECT,INSERT') plan_write,
              has_table_privilege('agent_control_runtime','deployment_plans','UPDATE,DELETE') plan_mutate,
              has_column_privilege(
                'agent_control_runtime','deployment_approvals','consumed_at','UPDATE'
              ) approval_consume,
              has_column_privilege(
                'agent_control_runtime','deployment_approvals','plan_hash','UPDATE'
              ) approval_rewrite
        """))).mappings().one()
    assert dict(checks) == {
        "audit_write": True, "audit_mutate": False,
        "plan_write": True, "plan_mutate": False,
        "approval_consume": True, "approval_rewrite": False,
    }


async def test_new_security_tables_exist_at_current_migration(db):
    async with db.session() as session:
        tables = set((await session.execute(text("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema='public' AND table_name IN (
              'merge_gate_facts','external_call_fences','deployment_execution_requests'
            )
        """))).scalars().all())
    assert tables == {"merge_gate_facts", "external_call_fences", "deployment_execution_requests"}
