"""Add database-backed control request idempotency and grant versions.

Revision ID: 20261129_04
Revises: 20261128_03
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_04"
down_revision = "20261128_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE control_requests(
          request_id text PRIMARY KEY,
          actor text NOT NULL,
          action text NOT NULL,
          resource_id text NOT NULL,
          request_hash text NOT NULL,
          response_json jsonb,
          created_at timestamptz NOT NULL DEFAULT now(),
          completed_at timestamptz
        )
    """)
    op.execute("ALTER TABLE role_grants ADD COLUMN version bigint NOT NULL DEFAULT 1")


def downgrade() -> None:
    """Destroy dashboard metadata only in a disposable development database."""
    op.execute("ALTER TABLE role_grants DROP COLUMN version")
    op.execute("DROP TABLE control_requests")
