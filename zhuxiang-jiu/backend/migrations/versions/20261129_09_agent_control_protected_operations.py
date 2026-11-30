"""Add optimistic delivery versions and protected-operation privileges.

Revision ID: 20261129_09
Revises: 20261129_08
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_09"
down_revision = "20261129_08"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE notification_deliveries
        ADD COLUMN version bigint NOT NULL DEFAULT 1
    """)
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_control_service') THEN
            CREATE ROLE agent_control_service LOGIN
              NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION INHERIT;
          END IF;
        END
        $$
    """)
    op.execute("""
        ALTER ROLE agent_control_service LOGIN
          NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION INHERIT
    """)
    op.execute("""
        GRANT agent_control_app,agent_control_runtime,agent_control_recovery
        TO agent_control_service
    """)
    op.execute("GRANT SELECT,INSERT,UPDATE ON policies TO agent_control_runtime")
    op.execute("GRANT SELECT,INSERT,UPDATE ON emergency_stops TO agent_control_runtime")
    op.execute("GRANT SELECT,INSERT,UPDATE ON control_requests TO agent_control_runtime")
    op.execute("GRANT INSERT,UPDATE ON runs TO agent_control_runtime")
    op.execute("GRANT INSERT ON task_revisions TO agent_control_runtime")
    op.execute("GRANT INSERT ON role_grants TO agent_control_runtime")
    op.execute("GRANT UPDATE(revoked_at,version) ON role_grants TO agent_control_runtime")
    op.execute("GRANT INSERT ON reauth_tickets TO agent_control_runtime")
    op.execute("GRANT UPDATE(consumed_at) ON reauth_tickets TO agent_control_runtime")
    op.execute("GRANT INSERT,UPDATE ON github_events TO agent_control_runtime")
    op.execute("GRANT USAGE,SELECT ON SEQUENCE audit_events_sequence_seq TO agent_control_runtime")


def downgrade() -> None:
    """Downgrade is intended only for an explicitly disposable database."""
    op.execute("REVOKE USAGE,SELECT ON SEQUENCE audit_events_sequence_seq FROM agent_control_runtime")
    op.execute("REVOKE INSERT,UPDATE ON github_events FROM agent_control_runtime")
    op.execute("REVOKE UPDATE(consumed_at) ON reauth_tickets FROM agent_control_runtime")
    op.execute("REVOKE INSERT ON reauth_tickets FROM agent_control_runtime")
    op.execute("REVOKE UPDATE(revoked_at,version) ON role_grants FROM agent_control_runtime")
    op.execute("REVOKE INSERT ON role_grants FROM agent_control_runtime")
    op.execute("REVOKE INSERT ON task_revisions FROM agent_control_runtime")
    op.execute("REVOKE INSERT,UPDATE ON runs FROM agent_control_runtime")
    op.execute("REVOKE SELECT,INSERT,UPDATE ON control_requests FROM agent_control_runtime")
    op.execute("REVOKE SELECT,INSERT,UPDATE ON emergency_stops FROM agent_control_runtime")
    op.execute("REVOKE SELECT,INSERT,UPDATE ON policies FROM agent_control_runtime")
    op.execute("DROP ROLE IF EXISTS agent_control_service")
    op.execute("ALTER TABLE notification_deliveries DROP COLUMN version")
