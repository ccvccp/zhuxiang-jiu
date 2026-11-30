"""Restrict application-role mutations of the audit chain.

Revision ID: 20261128_02
Revises: 20261128_01
Create Date: 2026-11-28
"""

from alembic import op


revision = "20261128_02"
down_revision = "20261128_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_control_app') THEN
            CREATE ROLE agent_control_app NOLOGIN;
          END IF;
        END
        $$
    """)
    op.execute("ALTER ROLE agent_control_app NOLOGIN")
    op.execute("REVOKE UPDATE, DELETE ON audit_events FROM PUBLIC")
    op.execute("REVOKE UPDATE, DELETE ON audit_events FROM agent_control_app")
    op.execute("GRANT USAGE ON SCHEMA public TO agent_control_app")
    op.execute("GRANT SELECT, INSERT ON audit_events TO agent_control_app")
    op.execute("""
        DO $$
        DECLARE
          audit_sequence text;
        BEGIN
          audit_sequence := pg_get_serial_sequence('audit_events', 'sequence');
          IF audit_sequence IS NOT NULL THEN
            EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE '
              || audit_sequence || ' TO agent_control_app';
          END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute("REVOKE ALL PRIVILEGES ON audit_events FROM agent_control_app")
    op.execute("REVOKE ALL PRIVILEGES ON SCHEMA public FROM agent_control_app")
    op.execute("""
        DO $$
        DECLARE
          audit_sequence text;
        BEGIN
          audit_sequence := pg_get_serial_sequence('audit_events', 'sequence');
          IF audit_sequence IS NOT NULL THEN
            EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE '
              || audit_sequence || ' FROM agent_control_app';
          END IF;
        END
        $$
    """)
    op.execute("DROP ROLE IF EXISTS agent_control_app")
