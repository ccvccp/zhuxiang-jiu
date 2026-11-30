"""Add versioned auto-merge policy, binding, decision, and stop facts.

Revision ID: 20261129_05
Revises: 20261129_04
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_05"
down_revision = "20261129_04"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE policies(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), policy_key text NOT NULL, version text NOT NULL,
          config_json jsonb NOT NULL, enabled boolean NOT NULL DEFAULT false, created_by text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(policy_key,version)
        )
    """)
    op.execute("""
        CREATE TABLE pull_request_bindings(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), repository_id bigint NOT NULL, pull_request integer NOT NULL,
          run_id text NOT NULL REFERENCES runs(run_id), task_id uuid NOT NULL REFERENCES tasks(id),
          revision_id uuid NOT NULL REFERENCES task_revisions(id), head_sha text NOT NULL,
          base_sha text NOT NULL, document_source_hash text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(repository_id,pull_request), CHECK(head_sha~'^[0-9a-f]{40}$'),
          CHECK(base_sha~'^[0-9a-f]{40}$')
        )
    """)
    op.execute("""
        CREATE TABLE merge_decisions(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), binding_id uuid NOT NULL REFERENCES pull_request_bindings(id),
          policy_version text NOT NULL, input_hash text NOT NULL, facts_json jsonb NOT NULL,
          eligible boolean NOT NULL, blockers_json jsonb NOT NULL, mode text NOT NULL,
          attempt_id uuid REFERENCES task_attempts(id), fencing_token bigint NOT NULL,
          decided_at timestamptz NOT NULL DEFAULT now(), UNIQUE(binding_id,policy_version,input_hash)
        )
    """)
    op.execute("""
        CREATE TABLE merge_operations(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), decision_id uuid UNIQUE NOT NULL REFERENCES merge_decisions(id),
          idempotency_key text UNIQUE NOT NULL, status text NOT NULL, requested_at timestamptz NOT NULL DEFAULT now(),
          completed_at timestamptz, merge_commit text NOT NULL DEFAULT '', error_text text NOT NULL DEFAULT '',
          CHECK(status IN ('pending','merged','reconciling','blocked','failed')),
          CHECK(merge_commit='' OR merge_commit~'^[0-9a-f]{40}$')
        )
    """)
    op.execute("""
        CREATE TABLE emergency_stops(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), scope_type text NOT NULL, scope_key text NOT NULL DEFAULT '',
          enabled boolean NOT NULL, reason text NOT NULL, actor text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(scope_type,scope_key),
          CHECK(scope_type IN ('global','repository','environment'))
        )
    """)


def downgrade() -> None:
    """Destroy auto-merge facts only in a disposable development database."""
    op.execute("DROP TABLE merge_operations")
    op.execute("DROP TABLE merge_decisions")
    op.execute("DROP TABLE pull_request_bindings")
    op.execute("DROP TABLE emergency_stops")
    op.execute("DROP TABLE policies")
