"""Persist trusted merge facts, external fences, and least-privilege roles.

Revision ID: 20261129_08
Revises: 20261129_07
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_08"
down_revision = "20261129_07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE task_attempts DROP CONSTRAINT task_attempts_status_check")
    op.execute("""
        ALTER TABLE task_attempts ADD CONSTRAINT task_attempts_status_check
        CHECK(status IN (
          'leased','running','paused','succeeded','failed','retry_wait',
          'reconciling','cancelled'
        ))
    """)
    op.execute("""
        ALTER TABLE notification_subscriptions
        ADD COLUMN digest_window_seconds integer NOT NULL DEFAULT 0,
        ADD CONSTRAINT notification_digest_window_valid
        CHECK(digest_window_seconds>=0 AND digest_window_seconds<=604800)
    """)
    op.execute("ALTER TABLE notification_subscriptions DROP CONSTRAINT notification_subscriptions_topic_channel_recipient_key")
    op.execute("""
        ALTER TABLE notification_subscriptions
        ADD CONSTRAINT notification_subscription_destination_window
        UNIQUE(topic,channel,recipient,digest_window_seconds)
    """)
    op.execute("""
        ALTER TABLE notification_deliveries
        ADD COLUMN delivery_fence bigint NOT NULL DEFAULT 0,
        ADD COLUMN digest_window_seconds integer NOT NULL DEFAULT 0,
        ADD CONSTRAINT notification_delivery_window_valid
        CHECK(digest_window_seconds>=0 AND digest_window_seconds<=604800)
    """)
    op.execute("ALTER TABLE notification_deliveries DROP CONSTRAINT notification_deliveries_event_id_channel_recipient_key")
    op.execute("""
        ALTER TABLE notification_deliveries
        ADD CONSTRAINT notification_delivery_destination_window
        UNIQUE(event_id,channel,recipient,digest_window_seconds)
    """)
    op.execute("""
        CREATE TABLE merge_gate_facts(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          binding_id uuid NOT NULL REFERENCES pull_request_bindings(id) ON DELETE CASCADE,
          source_artifact_id uuid NOT NULL REFERENCES artifacts(id),
          reviewed_source_hash text NOT NULL,
          review_blockers jsonb NOT NULL,
          unresolved_blocking_reviews integer NOT NULL,
          requested_merge_method text NOT NULL,
          quota_ok boolean NOT NULL,
          audit_ok boolean NOT NULL,
          service_account_valid boolean NOT NULL,
          lease_valid boolean NOT NULL,
          recorded_by text NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE(binding_id,source_artifact_id),
          CHECK(reviewed_source_hash~'^[0-9a-f]{64}$'),
          CHECK(jsonb_typeof(review_blockers)='array'),
          CHECK(unresolved_blocking_reviews>=0),
          CHECK(requested_merge_method IN ('squash','merge','rebase'))
        )
    """)
    op.execute("""
        CREATE TABLE external_call_fences(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          kind text NOT NULL,
          operation_id text NOT NULL,
          fencing_token bigint NOT NULL,
          accepted_at timestamptz NOT NULL DEFAULT now(),
          invalidated_at timestamptz,
          invalidation_reason text NOT NULL DEFAULT '',
          UNIQUE(kind,operation_id,fencing_token),
          CHECK(fencing_token>0)
        )
    """)
    op.execute("""
        CREATE INDEX external_call_fence_operation
        ON external_call_fences(kind,operation_id,accepted_at)
    """)
    op.execute("""
        CREATE TABLE deployment_execution_requests(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          approval_id uuid NOT NULL REFERENCES deployment_approvals(id),
          requested_by bigint NOT NULL,
          request_id text UNIQUE NOT NULL,
          dry_run boolean NOT NULL DEFAULT true,
          production boolean NOT NULL DEFAULT false,
          status text NOT NULL DEFAULT 'pending',
          created_at timestamptz NOT NULL DEFAULT now(),
          completed_at timestamptz,
          result_json jsonb NOT NULL DEFAULT '{}',
          CHECK(requested_by>0),
          CHECK(length(request_id)>0),
          CHECK(dry_run AND NOT production),
          CHECK(status IN ('pending','running','validated','blocked','failed'))
        )
    """)
    op.execute("""
        ALTER TABLE emergency_stops
        ADD COLUMN version bigint NOT NULL DEFAULT 1,
        ADD COLUMN requested_by bigint NOT NULL DEFAULT 0,
        ADD COLUMN request_id text NOT NULL DEFAULT '',
        ADD COLUMN revoked_at timestamptz,
        ADD COLUMN revoked_by bigint,
        ADD COLUMN revoke_request_id text NOT NULL DEFAULT '',
        ADD CONSTRAINT emergency_stop_requester_valid CHECK(requested_by>=0),
        ADD CONSTRAINT emergency_stop_revoker_valid
        CHECK(revoked_by IS NULL OR revoked_by>0)
    """)
    op.execute("""
        DO $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_control_runtime') THEN
            CREATE ROLE agent_control_runtime NOLOGIN;
          END IF;
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_control_recovery') THEN
            CREATE ROLE agent_control_recovery NOLOGIN;
          END IF;
        END
        $$
    """)
    op.execute("ALTER ROLE agent_control_runtime NOLOGIN")
    op.execute("ALTER ROLE agent_control_recovery NOLOGIN")
    op.execute("GRANT USAGE ON SCHEMA public TO agent_control_runtime,agent_control_recovery")
    op.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_control_recovery")
    op.execute("""
        GRANT SELECT,INSERT,UPDATE ON
          tasks,task_attempts,artifacts,scheduler_leases,schedule_runs,schedules,
          quota_accounts,quota_reservations,notification_outbox,
          notification_subscriptions,notification_deliveries,notification_inbox,
          pull_request_bindings,merge_gate_facts,merge_decisions,merge_operations,
          external_call_fences,environment_locks,deployment_attempts,
          deployment_step_evidence,deployment_execution_requests
        TO agent_control_runtime
    """)
    op.execute("""
        GRANT SELECT ON
          runs,task_revisions,task_dependencies,policies,deployment_plans,
          deployment_approvals,emergency_stops,control_requests,role_grants,
          reauth_tickets,backfill_run_index
        TO agent_control_runtime
    """)
    op.execute("GRANT INSERT ON deployment_plans,deployment_approvals TO agent_control_runtime")
    op.execute("GRANT SELECT,INSERT ON audit_events TO agent_control_runtime,agent_control_recovery")
    op.execute("GRANT USAGE,SELECT ON SEQUENCE agent_fencing_seq TO agent_control_runtime")
    op.execute("REVOKE UPDATE,DELETE ON audit_events FROM PUBLIC,agent_control_runtime,agent_control_recovery")
    op.execute("REVOKE UPDATE,DELETE ON deployment_plans FROM PUBLIC,agent_control_runtime,agent_control_recovery")
    op.execute("REVOKE UPDATE,DELETE ON deployment_approvals FROM PUBLIC,agent_control_runtime,agent_control_recovery")
    op.execute("""
        GRANT UPDATE(consumed_at,consumed_by_attempt,revoked_at)
        ON deployment_approvals TO agent_control_runtime
    """)


def downgrade() -> None:
    """Downgrade is intended only for an explicitly disposable database."""
    op.execute("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM agent_control_runtime,agent_control_recovery")
    op.execute("DROP ROLE IF EXISTS agent_control_recovery")
    op.execute("DROP ROLE IF EXISTS agent_control_runtime")
    op.execute("""
        ALTER TABLE emergency_stops
        DROP COLUMN version,DROP COLUMN requested_by,DROP COLUMN request_id,
        DROP COLUMN revoked_at,DROP COLUMN revoked_by,DROP COLUMN revoke_request_id
    """)
    op.execute("DROP TABLE deployment_execution_requests")
    op.execute("DROP TABLE external_call_fences")
    op.execute("DROP TABLE merge_gate_facts")
    op.execute("ALTER TABLE notification_deliveries DROP CONSTRAINT notification_delivery_destination_window")
    op.execute("ALTER TABLE notification_deliveries DROP COLUMN delivery_fence,DROP COLUMN digest_window_seconds")
    op.execute("ALTER TABLE notification_deliveries ADD UNIQUE(event_id,channel,recipient)")
    op.execute("ALTER TABLE notification_subscriptions DROP CONSTRAINT notification_subscription_destination_window")
    op.execute("ALTER TABLE notification_subscriptions DROP COLUMN digest_window_seconds")
    op.execute("ALTER TABLE notification_subscriptions ADD UNIQUE(topic,channel,recipient)")
    op.execute("ALTER TABLE task_attempts DROP CONSTRAINT task_attempts_status_check")
    op.execute("DELETE FROM task_attempts WHERE status='paused'")
    op.execute("ALTER TABLE task_attempts ADD CONSTRAINT task_attempts_status_check CHECK(status IN ('leased','running','succeeded','failed','retry_wait','reconciling','cancelled'))")
