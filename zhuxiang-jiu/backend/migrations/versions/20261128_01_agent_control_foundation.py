"""Create the persistent agent control foundation.

Revision ID: 20261128_01
Revises:
Create Date: 2026-11-28
"""

from alembic import op


revision = "20261128_01"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
    op.execute("""
        CREATE TABLE runs(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), run_id text UNIQUE NOT NULL,
          repository_id bigint NOT NULL, topic text NOT NULL, lifecycle text NOT NULL DEFAULT 'intake',
          document_revision integer NOT NULL DEFAULT 0, state_version bigint NOT NULL DEFAULT 1,
          paused boolean NOT NULL DEFAULT false, created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE tasks(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), run_id text NOT NULL REFERENCES runs(run_id),
          repository_id bigint NOT NULL, issue_number integer NOT NULL, task_type text NOT NULL,
          current_revision_id uuid, status text NOT NULL DEFAULT 'pending', priority integer NOT NULL DEFAULT 100,
          assignee text NOT NULL DEFAULT '', current_attempt_id uuid, state_version bigint NOT NULL DEFAULT 1,
          retry_count integer NOT NULL DEFAULT 0, next_run_at timestamptz NOT NULL DEFAULT now(),
          created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(repository_id, issue_number, task_type),
          CHECK(status IN ('pending','ready','leased','running','retry_wait','reconciling','blocked','succeeded','failed','cancelled'))
        )
    """)
    op.execute("""
        CREATE TABLE task_revisions(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), task_id uuid NOT NULL REFERENCES tasks(id),
          revision integer NOT NULL, dedupe_key text UNIQUE NOT NULL, input_json jsonb NOT NULL,
          input_hash text NOT NULL, external_side_effect boolean NOT NULL DEFAULT false,
          created_reason text NOT NULL, created_by text NOT NULL, previous_revision_id uuid,
          created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(task_id, revision)
        )
    """)
    op.execute("""
        ALTER TABLE tasks ADD CONSTRAINT tasks_current_revision_fk
          FOREIGN KEY(current_revision_id) REFERENCES task_revisions(id)
    """)
    op.execute("""
        CREATE TABLE task_dependencies(
          task_id uuid NOT NULL REFERENCES tasks(id), prerequisite_task_id uuid NOT NULL REFERENCES tasks(id),
          required_status text NOT NULL DEFAULT 'succeeded', PRIMARY KEY(task_id, prerequisite_task_id),
          CHECK(task_id <> prerequisite_task_id)
        )
    """)
    op.execute("CREATE SEQUENCE agent_fencing_seq")
    op.execute("""
        CREATE TABLE task_attempts(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), task_id uuid NOT NULL REFERENCES tasks(id),
          revision_id uuid NOT NULL REFERENCES task_revisions(id), attempt_number integer NOT NULL,
          worker_id text NOT NULL, lease_token_hash text NOT NULL, fencing_token bigint NOT NULL DEFAULT nextval('agent_fencing_seq'),
          status text NOT NULL, leased_at timestamptz NOT NULL, lease_expires_at timestamptz NOT NULL,
          heartbeat_at timestamptz NOT NULL, result_json jsonb NOT NULL DEFAULT '{}', error_text text NOT NULL DEFAULT '',
          finished_at timestamptz, UNIQUE(task_id, attempt_number), UNIQUE(fencing_token),
          CHECK(status IN ('leased','running','succeeded','failed','retry_wait','reconciling','cancelled'))
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_active_attempt_per_task ON task_attempts(task_id)
          WHERE status IN ('leased','running')
    """)
    op.execute("""
        CREATE TABLE schedules(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), schedule_key text UNIQUE NOT NULL,
          task_template jsonb NOT NULL, cron text NOT NULL, timezone text NOT NULL, enabled boolean NOT NULL DEFAULT false,
          next_fire_at timestamptz NOT NULL, misfire_policy text NOT NULL DEFAULT 'catch_up_once', version bigint NOT NULL DEFAULT 1,
          CHECK(misfire_policy IN ('catch_up_once','skip'))
        )
    """)
    op.execute("""
        CREATE TABLE schedule_runs(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), schedule_id uuid NOT NULL REFERENCES schedules(id),
          scheduled_for timestamptz NOT NULL, actual_at timestamptz NOT NULL, task_id uuid REFERENCES tasks(id),
          result text NOT NULL, UNIQUE(schedule_id, scheduled_for)
        )
    """)
    op.execute("""
        CREATE TABLE scheduler_leases(
          lease_name text PRIMARY KEY, owner_id text NOT NULL, fencing_token bigint NOT NULL,
          expires_at timestamptz NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE artifacts(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), run_id text NOT NULL REFERENCES runs(run_id),
          attempt_id uuid REFERENCES task_attempts(id), artifact_type text NOT NULL, path text NOT NULL,
          sha256 text NOT NULL, source text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(attempt_id, artifact_type, sha256)
        )
    """)
    op.execute("""
        CREATE TABLE audit_events(
          sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, event_id uuid UNIQUE NOT NULL DEFAULT gen_random_uuid(),
          actor text NOT NULL, action text NOT NULL, resource_type text NOT NULL, resource_id text NOT NULL,
          run_id text NOT NULL DEFAULT '', task_id text NOT NULL DEFAULT '', request_id text NOT NULL,
          occurred_at timestamptz NOT NULL DEFAULT now(), result text NOT NULL, reason text NOT NULL DEFAULT '',
          before_hash text NOT NULL DEFAULT '', after_hash text NOT NULL DEFAULT '', payload_json jsonb NOT NULL DEFAULT '{}',
          previous_hash text NOT NULL, chain_hash text UNIQUE NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE notification_outbox(
          event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), topic text NOT NULL, aggregate_id text NOT NULL,
          payload_json jsonb NOT NULL, status text NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
          available_at timestamptz NOT NULL DEFAULT now(), created_at timestamptz NOT NULL DEFAULT now(),
          CHECK(status IN ('pending','delivering','delivered','dead'))
        )
    """)
    op.execute("REVOKE UPDATE, DELETE ON audit_events FROM PUBLIC")


def downgrade() -> None:
    """Destroy an empty development database only; never use in production."""
    op.execute("DROP TABLE notification_outbox")
    op.execute("DROP TABLE audit_events")
    op.execute("DROP TABLE artifacts")
    op.execute("DROP TABLE scheduler_leases")
    op.execute("DROP TABLE schedule_runs")
    op.execute("DROP TABLE schedules")
    op.execute("DROP TABLE task_attempts")
    op.execute("DROP TABLE task_dependencies")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT tasks_current_revision_fk")
    op.execute("DROP TABLE task_revisions")
    op.execute("DROP TABLE tasks")
    op.execute("DROP TABLE runs")
    op.execute("DROP SEQUENCE agent_fencing_seq")
    op.execute("DROP EXTENSION IF EXISTS pgcrypto")
