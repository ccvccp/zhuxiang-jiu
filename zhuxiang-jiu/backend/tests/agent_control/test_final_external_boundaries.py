"""Final-review regressions for external I/O, trusted facts, and fencing."""

import asyncio
import hashlib
import secrets
from datetime import datetime, timezone, UTC

import pytest
from sqlalchemy import text

from agent_control.deployment_approval import ApprovalDenied, DeploymentApprovalService
from agent_control.deployment_contracts import DeploymentPlan, DeploymentStep
from agent_control.github_client import GitHubClient
from agent_control.merge_service import MergeService
from agent_control.notifications import NotificationDispatcher
from agent_control.rbac import AuthorizationDenied, Principal, RBACService
from test_merge_service import (
    HEAD_SHA,
    NUMBER,
    REPOSITORY,
    fake_github as fake_github,
    merge_context as merge_context,
)

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
async def clean_external_state(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,external_call_fences,merge_gate_facts,
                     notification_inbox,notification_deliveries,notification_subscriptions,
                     deployment_step_evidence,environment_locks,deployment_attempts,
                     deployment_approvals,deployment_plans,role_grants,reauth_tickets
        """))
    yield


async def notification_claim(db):
    async with db.session() as session:
        (await session.execute(text("""
            INSERT INTO notification_outbox(topic,aggregate_id,payload_json)
            VALUES('task.succeeded','final','{}') RETURNING event_id
        """))).scalar_one()
        await session.execute(text("""
            INSERT INTO notification_subscriptions(topic,channel,recipient)
            VALUES('task.succeeded','inbox','owner')
        """))
    dispatcher = NotificationDispatcher(db, {}, now=lambda: datetime.now(UTC))
    claim = await dispatcher._claim(datetime.now(UTC), set())
    assert claim is not None
    return dispatcher, claim


async def test_C02_stale_completion_cannot_overwrite_reclaimed_delivery(db):
    dispatcher, first = await notification_claim(db)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE notification_deliveries SET lease_expires_at=now()-interval '1 second' "
            "WHERE id=:id"
        ), {"id": first["delivery_id"]})
    await dispatcher._recover_stale(datetime.now(UTC))
    reclaimed = await dispatcher._claim(datetime.now(UTC), set())
    assert reclaimed is not None
    assert reclaimed["previous_status"] == "reconciling"
    assert await dispatcher._success(first, "stale-writer") == "superseded"
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM notification_deliveries WHERE id=:id"
        ), {"id": first["delivery_id"]})).scalar_one() == "reconciling"


async def test_I10_digest_windows_are_part_of_subscription_identity(db):
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO notification_subscriptions(
              topic,channel,recipient,digest_window_seconds
            ) VALUES
              ('task.succeeded','inbox','owner',60),
              ('task.succeeded','inbox','owner',3600)
        """))
        rows = (await session.execute(text("""
            SELECT digest_window_seconds FROM notification_subscriptions
            WHERE topic='task.succeeded' ORDER BY digest_window_seconds
        """))).scalars().all()
    assert rows == [60, 3600]


async def test_I09_github_and_zhuchuang_io_never_hold_operation_row_lock(
    merge_context, fake_github, db,
):
    fake_github.merge_error = TimeoutError("controlled timeout")
    record = await MergeService(db, fake_github, mode="enforced").decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    async with db.session() as session:
        operation_id = (await session.execute(text(
            "SELECT id FROM merge_operations WHERE decision_id=:decision"
        ), {"decision": record.decision_id})).scalar_one()
    locked_during_fetch = []

    async def fetch_merge_state(repository, number):
        async with db.session() as session:
            locked_during_fetch.append((await session.execute(text("""
                SELECT count(*) FROM pg_stat_activity
                WHERE datname=current_database() AND pid<>pg_backend_pid()
                  AND state='idle in transaction'
                  AND query LIKE '%FROM merge_operations o%FOR UPDATE OF o%'
            """))).scalar_one())
        from agent_control.github_client import MergeState
        return MergeState(False, "", HEAD_SHA, "main")

    fake_github.fetch_merge_state = fetch_merge_state
    from agent_control.merge_reconciler import MergeReconciler
    await MergeReconciler(db, fake_github).reconcile(operation_id)
    assert locked_during_fetch == [0]


async def test_I11_model_json_cannot_supply_merge_gate_facts(
    merge_context, fake_github, db,
):
    async with db.session() as session:
        await session.execute(text("TRUNCATE merge_gate_facts"))
    record = await MergeService(db, fake_github, mode="shadow").decide_and_execute(
        merge_context.lease, REPOSITORY, NUMBER, HEAD_SHA,
    )
    assert record.eligible is False
    assert "local_facts_unavailable" in record.blockers
    assert fake_github.fetch_calls == []


async def test_M01_gate_facts_require_matching_delivered_artifact(merge_context, db):
    service = MergeService(db, object(), mode="shadow")
    with pytest.raises(ValueError, match="delivered source artifact"):
        await service.record_gate_facts(
            merge_context.lease, merge_context.binding_id,
            source_artifact_id=__import__("uuid").uuid4(),
            reviewed_source_hash="f" * 64,
            review_blockers=[], unresolved_blocking_reviews=0,
            requested_merge_method="squash", quota_ok=True, audit_ok=True,
            service_account_valid=True, lease_valid=True,
        )


async def test_I14_external_call_fence_persists_acceptance_and_invalidation(db):
    from agent_control.external_fences import ExternalCallFence, InvalidatedExternalCall

    fences = ExternalCallFence(db)
    call_id = await fences.accept("github.merge", "final-operation", 1)
    assert await fences.is_current(call_id, "final-operation", 1) is True
    await fences.invalidate("final-operation", "cancel requested")
    assert await fences.is_current(call_id, "final-operation", 1) is False
    with pytest.raises(InvalidatedExternalCall):
        await fences.assert_current(call_id, "final-operation", 1)


def test_I15_changes_requested_review_must_match_current_head():
    reviews = [{
        "user": {"login": "carol"}, "state": "CHANGES_REQUESTED",
        "commit_id": "0" * 40,
    }]
    approved, changes = GitHubClient._reviewers(reviews, "a" * 40)
    assert approved == ()
    assert changes == ()


def test_I15_unresolved_review_threads_use_independent_current_head_facts():
    threads = [
        {"id": "t1", "isResolved": False, "isOutdated": False,
         "comments": {"nodes": [{"commit": {"oid": "a" * 40}}]}},
        {"id": "t2", "isResolved": True, "isOutdated": False,
         "comments": {"nodes": [{"commit": {"oid": "a" * 40}}]}},
        {"id": "t3", "isResolved": False, "isOutdated": True,
         "comments": {"nodes": [{"commit": {"oid": "0" * 40}}]}},
    ]
    assert GitHubClient._unresolved_review_threads(threads, "a" * 40) == 1
    with pytest.raises(ValueError, match="review thread"):
        GitHubClient._unresolved_review_threads([{"id": "broken"}], "a" * 40)


async def test_I16_service_account_cannot_execute_production_but_scoped_human_can(db):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO role_grants(
              subject_user_id,role,repository_id,environment,granted_by,request_id
            ) VALUES
              (1,'production_approver',1,'production',1,'final-production-human'),
              (2,'system_owner',NULL,'',1,'final-production-service')
        """))
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})
    rbac = RBACService(db)
    await rbac.require(
        Principal(1, "human", "session"), "deployment.execute", repository_id=1,
        run_id="run", environment="production", reauth_token=token,
    )
    with pytest.raises(AuthorizationDenied, match="service accounts"):
        await rbac.require(
            Principal(2, "service", "session", service_account=True),
            "deployment.execute", repository_id=1, environment="production",
            reauth_token="not-used",
        )


async def test_I17_production_approval_requires_verified_merged_baseline(db, run_id):
    plan = DeploymentPlan(
        run_id=run_id, environment="production", merge_commit="d" * 40,
        steps=(DeploymentStep("service.prepare", "dry-run", {"service": "web"}, True),),
        health_checks=(DeploymentStep("service.health", "dry-run", {"path": "/health"}, False),),
        rollback_steps=(), irreversible_steps=(), expected_revision=1,
    )
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=1 WHERE run_id=:run"
        ), {"run": run_id})
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,run_id,environment,granted_by,request_id)
            VALUES(1,'production_approver',1,:run,'production',1,'final-production-approval')
        """), {"run": run_id})
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})
    async def ready_probe(_plan):
        return True

    approvals = DeploymentApprovalService(db, readiness_probe=ready_probe)
    with pytest.raises(ApprovalDenied, match="merged baseline"):
        await approvals.approve(
            Principal(1, "approver", "session"), plan, token,
            approvals.present(plan).confirmation, "final-production-baseline",
        )


async def test_I17_emergency_stop_stores_version_authorization_and_revocation_columns(db):
    async with db.session() as session:
        columns = set((await session.execute(text("""
            SELECT column_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name='emergency_stops'
        """))).scalars().all())
    assert {
        "version", "requested_by", "request_id", "revoked_at",
        "revoked_by", "revoke_request_id",
    }.issubset(columns)


async def test_I18_restore_reapplies_runtime_and_recovery_privileges():
    from scripts.restore_agent_control_drill import _restore_runtime_privileges

    class Connection:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(statement)

        async def fetchval(self, query):
            return "restore_operator"

    connection = Connection()
    await _restore_runtime_privileges(connection)
    sql = "\n".join(connection.statements)
    assert "agent_control_runtime" in sql
    assert "agent_control_recovery" in sql
    assert "GRANT" in sql


async def test_I20_lease_supervisor_renews_task_notification_and_environment_fences(db):
    from agent_control.lease_supervisor import LeaseSupervisor

    calls = []

    class Provider:
        def __init__(self, name):
            self.name = name

        async def renew(self, lease):
            calls.append(self.name)
            return True

    supervisor = LeaseSupervisor(interval_seconds=0.01)
    supervisor.add(Provider("task"), object())
    supervisor.add(Provider("notification"), object())
    supervisor.add(Provider("environment"), object())
    await supervisor.start()
    await asyncio.sleep(0.035)
    await supervisor.stop()
    assert set(calls) == {"task", "notification", "environment"}
