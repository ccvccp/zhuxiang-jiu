"""Bind merge gate facts to trusted probes, head, and observation time.

Revision ID: 20261129_10
Revises: 20261129_09
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_10"
down_revision = "20261129_09"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE merge_gate_facts
        ADD COLUMN fact_source text NOT NULL DEFAULT 'legacy_untrusted',
        ADD COLUMN head_sha text,
        ADD COLUMN observed_at timestamptz
    """)
    op.execute("""
        ALTER TABLE merge_gate_facts
        ADD CONSTRAINT merge_gate_facts_head_sha_valid
        CHECK(head_sha IS NULL OR head_sha~'^[0-9a-f]{40}$')
    """)


def downgrade() -> None:
    """Downgrade is intended only for an explicitly disposable database."""
    op.execute("ALTER TABLE merge_gate_facts DROP CONSTRAINT merge_gate_facts_head_sha_valid")
    op.execute("""
        ALTER TABLE merge_gate_facts
        DROP COLUMN observed_at,
        DROP COLUMN head_sha,
        DROP COLUMN fact_source
    """)
