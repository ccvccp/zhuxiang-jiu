"""Add immutable deployment plans and one-time deployment approvals.

Revision ID: 20261129_06
Revises: 20261129_05
Create Date: 2026-11-29
"""

from alembic import op


revision = "20261129_06"
down_revision = "20261129_05"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE deployment_plans(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          run_id text NOT NULL REFERENCES runs(run_id),
          environment text NOT NULL,
          merge_commit text NOT NULL,
          plan_hash text UNIQUE NOT NULL,
          plan_json jsonb NOT NULL,
          expected_revision integer NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          CHECK(environment~'^[a-z][a-z0-9-]{1,62}$'),
          CHECK(merge_commit~'^[0-9a-f]{40}$'),
          CHECK(plan_hash~'^[0-9a-f]{64}$'),
          CHECK(expected_revision>0),
          CHECK(jsonb_typeof(plan_json)='object')
        )
    """)
    op.execute("""
        CREATE TABLE deployment_approvals(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          plan_id uuid NOT NULL REFERENCES deployment_plans(id),
          run_id text NOT NULL REFERENCES runs(run_id),
          environment text NOT NULL,
          merge_commit text NOT NULL,
          plan_hash text NOT NULL,
          scope text NOT NULL,
          approved_by bigint NOT NULL,
          request_id text UNIQUE NOT NULL,
          approved_at timestamptz NOT NULL DEFAULT now(),
          expires_at timestamptz NOT NULL,
          consumed_at timestamptz,
          consumed_by_attempt uuid,
          revoked_at timestamptz,
          CHECK(environment~'^[a-z][a-z0-9-]{1,62}$'),
          CHECK(merge_commit~'^[0-9a-f]{40}$'),
          CHECK(plan_hash~'^[0-9a-f]{64}$'),
          CHECK(scope=('deployment:'||environment||'@'||merge_commit)),
          CHECK(approved_by>0),
          CHECK(length(request_id)>0),
          CHECK(expires_at>approved_at),
          CHECK(consumed_at IS NULL OR consumed_at>=approved_at),
          CHECK(revoked_at IS NULL OR revoked_at>=approved_at)
        )
    """)
    op.execute("""
        CREATE TABLE deployment_attempts(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          approval_id uuid UNIQUE NOT NULL REFERENCES deployment_approvals(id),
          run_id text NOT NULL REFERENCES runs(run_id),
          environment text NOT NULL,
          merge_commit text NOT NULL,
          plan_hash text NOT NULL,
          fencing_token bigint UNIQUE NOT NULL,
          status text NOT NULL,
          current_step_index integer NOT NULL DEFAULT 0,
          created_at timestamptz NOT NULL DEFAULT now(),
          finished_at timestamptz,
          evidence_json jsonb NOT NULL DEFAULT '{}',
          CHECK(environment~'^[a-z][a-z0-9-]{1,62}$'),
          CHECK(merge_commit~'^[0-9a-f]{40}$'),
          CHECK(plan_hash~'^[0-9a-f]{64}$'),
          CHECK(fencing_token>0),
          CHECK(status IN ('authorized','running','awaiting_safe_stop','succeeded','failed','rolled_back','blocked')),
          CHECK(current_step_index>=0),
          CHECK(finished_at IS NULL OR finished_at>=created_at),
          CHECK(jsonb_typeof(evidence_json)='object')
        )
    """)
    op.execute("""
        CREATE TABLE environment_locks(
          environment text PRIMARY KEY,
          run_id text NOT NULL REFERENCES runs(run_id),
          deployment_attempt_id uuid REFERENCES deployment_attempts(id),
          fencing_token bigint UNIQUE NOT NULL,
          owner_id text NOT NULL,
          expires_at timestamptz NOT NULL,
          state text NOT NULL DEFAULT 'held',
          CHECK(environment~'^[a-z][a-z0-9-]{1,62}$'),
          CHECK(fencing_token>0),
          CHECK(length(owner_id)>0),
          CHECK(state IN ('held','released','fenced'))
        )
    """)
    op.execute("""
        CREATE TABLE deployment_step_evidence(
          id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
          attempt_id uuid NOT NULL REFERENCES deployment_attempts(id),
          step_index integer NOT NULL,
          step_id text NOT NULL,
          kind text NOT NULL,
          result text NOT NULL,
          started_at timestamptz NOT NULL,
          finished_at timestamptz NOT NULL,
          output_summary text NOT NULL,
          evidence_hash text NOT NULL,
          UNIQUE(attempt_id,step_index,kind),
          CHECK(step_index>=0),
          CHECK(step_id~'^[a-z][a-z0-9_.-]{1,100}$'),
          CHECK(kind IN ('execute','health','rollback')),
          CHECK(result IN ('passed','failed','skipped')),
          CHECK(finished_at>=started_at),
          CHECK(evidence_hash~'^[0-9a-f]{64}$')
        )
    """)
    op.execute("""
        CREATE FUNCTION reject_deployment_plan_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          RAISE EXCEPTION 'deployment plan history is immutable';
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER deployment_plans_immutable
        BEFORE UPDATE OR DELETE ON deployment_plans
        FOR EACH ROW EXECUTE FUNCTION reject_deployment_plan_mutation()
    """)
    op.execute("""
        CREATE FUNCTION protect_deployment_approval_history() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP='DELETE'
            OR NEW.plan_id IS DISTINCT FROM OLD.plan_id
            OR NEW.run_id IS DISTINCT FROM OLD.run_id
            OR NEW.environment IS DISTINCT FROM OLD.environment
            OR NEW.merge_commit IS DISTINCT FROM OLD.merge_commit
            OR NEW.plan_hash IS DISTINCT FROM OLD.plan_hash
            OR NEW.scope IS DISTINCT FROM OLD.scope
            OR NEW.approved_by IS DISTINCT FROM OLD.approved_by
            OR NEW.request_id IS DISTINCT FROM OLD.request_id
            OR NEW.approved_at IS DISTINCT FROM OLD.approved_at
            OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
            OR (OLD.consumed_at IS NOT NULL AND NEW.consumed_at IS DISTINCT FROM OLD.consumed_at)
            OR (OLD.consumed_at IS NULL AND NEW.consumed_at IS NULL AND NEW.consumed_by_attempt IS DISTINCT FROM OLD.consumed_by_attempt)
            OR (OLD.consumed_by_attempt IS NOT NULL AND NEW.consumed_by_attempt IS DISTINCT FROM OLD.consumed_by_attempt)
            OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
          THEN
            RAISE EXCEPTION 'deployment approval history is immutable';
          END IF;
          RETURN NEW;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER deployment_approvals_immutable
        BEFORE UPDATE OR DELETE ON deployment_approvals
        FOR EACH ROW EXECUTE FUNCTION protect_deployment_approval_history()
    """)
    op.execute("REVOKE UPDATE,DELETE ON deployment_plans FROM PUBLIC")
    op.execute("REVOKE UPDATE,DELETE ON deployment_plans FROM agent_control_app")
    op.execute("REVOKE UPDATE,DELETE ON deployment_approvals FROM PUBLIC")
    op.execute("REVOKE UPDATE,DELETE ON deployment_approvals FROM agent_control_app")
    op.execute("GRANT SELECT,INSERT ON deployment_plans TO agent_control_app")
    op.execute("GRANT SELECT,INSERT ON deployment_approvals TO agent_control_app")
    op.execute("""
        GRANT UPDATE(consumed_at,consumed_by_attempt,revoked_at)
        ON deployment_approvals TO agent_control_app
    """)


def downgrade() -> None:
    """Destroy production authorization facts only in a disposable database."""
    op.execute("DROP TABLE deployment_step_evidence")
    op.execute("DROP TABLE environment_locks")
    op.execute("DROP TABLE deployment_attempts")
    op.execute("DROP TABLE deployment_approvals")
    op.execute("DROP TABLE deployment_plans")
    op.execute("DROP FUNCTION protect_deployment_approval_history")
    op.execute("DROP FUNCTION reject_deployment_plan_mutation")
