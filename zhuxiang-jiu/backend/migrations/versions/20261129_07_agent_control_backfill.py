"""Preserve historical backfill facts without overloading unrelated run columns.

Revision ID: 20261129_07
Revises: 20261129_06
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_07"
down_revision = "20261129_06"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE backfill_run_index(
          run_id text PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
          repository_id bigint NOT NULL,
          repository text NOT NULL,
          repo_commit text NOT NULL,
          document_revision integer NOT NULL,
          merge_commit text NOT NULL,
          external_id text NOT NULL,
          manifest_sha256 text NOT NULL,
          chapters_sha256 text NOT NULL,
          review_sha256 text NOT NULL,
          docx_path text NOT NULL,
          docx_sha256 text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          CHECK(repository_id>0),
          CHECK(length(repository)>0),
          CHECK(repo_commit~'^[0-9a-f]{40}$'),
          CHECK(document_revision>=0),
          CHECK(merge_commit='' OR merge_commit~'^[0-9a-f]{40}$'),
          CHECK(manifest_sha256~'^[0-9a-f]{64}$'),
          CHECK(chapters_sha256~'^[0-9a-f]{64}$'),
          CHECK(review_sha256~'^[0-9a-f]{64}$'),
          CHECK(docx_sha256='' OR docx_sha256~'^[0-9a-f]{64}$'),
          CHECK((docx_path='')=(docx_sha256=''))
        )
    """)
    # The original artifacts constraint does not deduplicate NULL attempt IDs.
    # Writers still take a per-run advisory xact lock and precisely read first.
    op.execute("""
        CREATE UNIQUE INDEX artifacts_backfill_identity
        ON artifacts(run_id,artifact_type,sha256)
        WHERE attempt_id IS NULL AND source='backfill'
    """)
    op.execute("GRANT SELECT,INSERT ON backfill_run_index TO agent_control_app")


def downgrade() -> None:
    """Destroy backfill indexes only in an explicitly disposable database."""
    op.execute("DROP INDEX artifacts_backfill_identity")
    op.execute("DROP TABLE backfill_run_index")
