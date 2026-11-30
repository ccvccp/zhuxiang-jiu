"""Add collaboration RBAC, quotas, GitHub ingestion, and notification delivery.

Includes scoped role grants and one-time MFA reauthentication tickets, quota
accounts and reservations, idempotent GitHub event facts, and subscription,
delivery, and inbox tables for transactional notification outbox dispatch.

Revision ID: 20261128_03
Revises: 20261128_02
Create Date: 2026-11-28
"""

from alembic import op


revision = "20261128_03"
down_revision = "20261128_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE role_grants(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), subject_user_id bigint NOT NULL,
          role text NOT NULL, repository_id bigint, run_id text NOT NULL DEFAULT '',
          environment text NOT NULL DEFAULT '', valid_from timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz, revoked_at timestamptz, granted_by bigint NOT NULL,
          request_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
          CHECK(role IN ('viewer','operator','maintainer','production_approver',
                         'system_admin','system_owner','service_account')),
          CHECK(repository_id IS NOT NULL OR role='system_owner')
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX active_exact_role_grant
          ON role_grants(subject_user_id,role,coalesce(repository_id,0),run_id,environment)
          WHERE revoked_at IS NULL
    """)
    op.execute("""
        CREATE TABLE reauth_tickets(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id bigint NOT NULL,
          token_hash text UNIQUE NOT NULL, expires_at timestamptz NOT NULL,
          consumed_at timestamptz, mfa_verified boolean NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE quota_accounts(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), scope_type text NOT NULL, scope_key text NOT NULL,
          max_concurrency integer, max_model_calls bigint, max_tokens bigint,
          max_runtime_seconds bigint, max_github_calls bigint, version bigint NOT NULL DEFAULT 1,
          created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(scope_type,scope_key),
          CHECK(scope_type IN ('user','repository','run','model','worker'))
        )
    """)
    op.execute("""
        CREATE TABLE quota_reservations(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), account_id uuid NOT NULL REFERENCES quota_accounts(id),
          task_id uuid NOT NULL REFERENCES tasks(id), attempt_id uuid REFERENCES task_attempts(id),
          model_calls bigint NOT NULL, tokens bigint NOT NULL, runtime_seconds bigint NOT NULL, github_calls bigint NOT NULL,
          actual_json jsonb NOT NULL DEFAULT '{}', status text NOT NULL DEFAULT 'reserved',
          created_at timestamptz NOT NULL DEFAULT now(), settled_at timestamptz,
          CHECK(status IN ('reserved','settled','released'))
        )
    """)
    op.execute("""
        CREATE TABLE github_events(
          event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), delivery_id text UNIQUE NOT NULL,
          event_type text NOT NULL, payload_hash text NOT NULL, payload_json jsonb NOT NULL,
          status text NOT NULL DEFAULT 'received', task_id uuid REFERENCES tasks(id),
          error_text text NOT NULL DEFAULT '', received_at timestamptz NOT NULL DEFAULT now(),
          processed_at timestamptz, CHECK(status IN ('received','processed','failed'))
        )
    """)
    op.execute("""
        CREATE TABLE notification_subscriptions(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(), topic text NOT NULL, channel text NOT NULL,
          recipient text NOT NULL, quiet_start smallint, quiet_end smallint,
          timezone text NOT NULL DEFAULT 'UTC', enabled boolean NOT NULL DEFAULT true,
          UNIQUE(topic,channel,recipient),
          CHECK(quiet_start BETWEEN 0 AND 23), CHECK(quiet_end BETWEEN 0 AND 23),
          CHECK((quiet_start IS NULL) = (quiet_end IS NULL))
        )
    """)
    op.execute("""
        CREATE TABLE notification_deliveries(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          event_id uuid NOT NULL REFERENCES notification_outbox(event_id),
          channel text NOT NULL, recipient text NOT NULL, external_id text NOT NULL DEFAULT '',
          status text NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
          last_error text NOT NULL DEFAULT '', delivered_at timestamptz,
          next_attempt_at timestamptz NOT NULL DEFAULT now(), lease_expires_at timestamptz,
          updated_at timestamptz NOT NULL DEFAULT now(), UNIQUE(event_id,channel,recipient),
          CHECK(status IN ('pending','delivering','delivered','reconciling','dead'))
        )
    """)
    op.execute("""
        CREATE INDEX notification_delivery_claim
          ON notification_deliveries(event_id,status,next_attempt_at)
    """)
    op.execute("""
        CREATE TABLE notification_inbox(
          delivery_id uuid PRIMARY KEY REFERENCES notification_deliveries(id), recipient text NOT NULL,
          topic text NOT NULL, payload_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE notification_inbox")
    op.execute("DROP TABLE notification_deliveries")
    op.execute("DROP TABLE notification_subscriptions")
    op.execute("DROP TABLE github_events")
    op.execute("DROP TABLE quota_reservations")
    op.execute("DROP TABLE quota_accounts")
    op.execute("DROP TABLE reauth_tickets")
    op.execute("DROP TABLE role_grants")
