"""Final-review regressions for state, quota, audit, and authorization integrity."""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone, UTC
from uuid import uuid4

import pytest
from sqlalchemy import text

from agent_control.claims import ClaimService, StaleLease
from agent_control.operations import ControlOperations
from agent_control.quota import QuotaService, Usage
from agent_control.rbac import AuthorizationDenied, Principal
from agent_control.scheduler import Scheduler
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
async def clean_auxiliary_state(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,external_call_fences,merge_gate_facts,
                     deployment_step_evidence,environment_locks,deployment_attempts,
                     deployment_approvals,deployment_plans,role_grants,reauth_tickets,
                     quota_reservations,quota_accounts,emergency_stops,control_requests
        """))
    yield


async def ready_task(db, run_id, issue=900):
    tasks = TaskService(db)
    view = await tasks.upsert_revision(
        repository_id=1,
        issue_number=issue,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "final review"},
        created_by="final-review",
    )
    await tasks.mark_ready(view.task_id)
    return view


async def claimed_task(db, run_id, issue=900):
    view = await ready_task(db, run_id, issue)
    lease = await ClaimService(db).claim("final-worker", {"develop"})
    assert lease is not None
    return view, lease


def usage(model_calls=1):
    return Usage(model_calls, 2, 3, 1, 5)


async def test_C03_completion_rejects_non_executable_task_states(db, run_id):
    for index, status in enumerate(
        ("blocked", "retry_wait", "cancelled", "reconciling"), 910,
    ):
        view, lease = await claimed_task(db, run_id, index)
        async with db.session() as session:
            await session.execute(text(
                "UPDATE tasks SET status=:status WHERE id=:task"
            ), {"status": status, "task": view.task_id})
        try:
            await ClaimService(db).complete(lease, {"unexpected": True}, usage=usage())
        except StaleLease:
            pass
        else:
            raise AssertionError(f"unexpected completion from {status}")
        async with db.session() as session:
            assert (await session.execute(text(
                "SELECT status FROM tasks WHERE id=:task"
            ), {"task": view.task_id})).scalar_one() == status
            # Isolate the next rejected terminal write without changing this case's assertion.
            await session.execute(text(
                "UPDATE task_attempts SET status='cancelled' WHERE id=:attempt"
            ), {"attempt": lease.attempt_id})
            await session.execute(text(
                "UPDATE tasks SET status='cancelled',current_attempt_id=NULL WHERE id=:task"
            ), {"task": view.task_id})


async def test_I01_deduplicated_terminal_schedule_replay_is_skipped_not_ready(db, run_id):
    now = datetime.now(UTC)
    window = now - timedelta(minutes=1)
    template = {
        "repository_id": 1,
        "issue_number": 920,
        "task_type": "develop",
        "run_id": run_id,
        "input_payload": {
            "body": "scheduled replay",
            "_agent_schedule": {"schedule_key": "final-replay", "scheduled_for": window.isoformat()},
        },
    }
    tasks = TaskService(db)
    view = await tasks.upsert_revision(
        repository_id=1, issue_number=920, task_type="develop", run_id=run_id,
        input_payload=template["input_payload"], created_by="final-review",
    )
    async with db.session() as session:
        await session.execute(text(
            "UPDATE tasks SET status='cancelled' WHERE id=:task"
        ), {"task": view.task_id})
        await session.execute(text("""
            INSERT INTO schedules(
              schedule_key,task_template,cron,timezone,enabled,next_fire_at
            ) VALUES('final-replay',CAST(:template AS jsonb),'* * * * *','UTC',true,:window)
        """), {"template": __import__("json").dumps(template), "window": window})
    scheduler = Scheduler(db, "final-scheduler")
    assert await scheduler.acquire_leadership(now) is not None
    report = await scheduler.run_once(now)
    assert report.created == 0
    assert report.skipped == 1
    async with db.session() as session:
        task_status = (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one()
        result = (await session.execute(text(
            "SELECT result FROM schedule_runs"
        ))).scalar_one()
    assert task_status == "cancelled"
    assert result == "skipped_existing"


async def test_I02_recovery_releases_expired_attempt_quota(db, run_id):
    _view, lease = await claimed_task(db, run_id, 930)
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO quota_accounts(scope_type,scope_key) VALUES('run',:run)"
        ), {"run": run_id})
        # Bind a reservation explicitly to keep this regression independent of claim defaults.
        await session.execute(text("""
            INSERT INTO quota_reservations(
              account_id,task_id,attempt_id,model_calls,tokens,runtime_seconds,github_calls
            ) SELECT id,:task,:attempt,1,1,1,1 FROM quota_accounts WHERE scope_key=:run
        """), {"task": lease.task_id, "attempt": lease.attempt_id, "run": run_id})
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:attempt"
        ), {"attempt": lease.attempt_id})
    report = await Scheduler(db, "final-recovery").recover_expired(datetime.now(UTC))
    assert report.retry_wait == 1
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM quota_reservations WHERE attempt_id=:attempt"
        ), {"attempt": lease.attempt_id})).scalar_one() == "released"


async def test_I03_run_usage_sums_accounts_instead_of_taking_max(db, run_id):
    view, lease = await claimed_task(db, run_id, 940)
    async with db.session() as session:
        for scope, key in (("run", run_id), ("repository", "1")):
            await session.execute(text(
                "INSERT INTO quota_accounts(scope_type,scope_key) VALUES(:scope,:key)"
            ), {"scope": scope, "key": key})
        await session.execute(text("""
            INSERT INTO quota_reservations(
              account_id,task_id,attempt_id,model_calls,tokens,runtime_seconds,github_calls,
              status,actual_json,settled_at
            )
            SELECT id,:task,:attempt,2,7,5,1,'settled','{}',now()
            FROM quota_accounts
        """), {"task": view.task_id, "attempt": lease.attempt_id})
    result = await QuotaService(db).run_usage(run_id)
    assert result["model_calls"] == 4
    assert result["tokens"] == 14


async def test_I04_pause_resume_preserves_attempt_and_revokes_then_restores_ownership(db, run_id):
    view, lease = await claimed_task(db, run_id, 950)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(1,'system_owner',NULL,1,'final-owner')
        """))
        version = (await session.execute(text(
            "SELECT state_version FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one()
    operations = ControlOperations(db)
    principal = Principal(1, "owner", "session")
    paused = await operations.pause(principal, str(view.task_id), version, "final-pause-0001", "test")
    assert paused["attemptId"] == str(lease.attempt_id)
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT t.status task_status,t.current_attempt_id,a.status attempt_status
            FROM tasks t JOIN task_attempts a ON a.id=t.current_attempt_id WHERE t.id=:task
        """), {"task": view.task_id})).mappings().one()
    assert dict(row) == {
        "task_status": "blocked", "current_attempt_id": lease.attempt_id,
        "attempt_status": "paused",
    }
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(lease, {"unexpected": True}, usage=usage())
    resumed = await operations.resume(
        principal, str(view.task_id), paused["version"], "final-resume-0001", "test",
    )
    assert resumed["attemptId"] == str(lease.attempt_id)
    assert resumed["status"] == "running"
    assert await ClaimService(db).heartbeat(lease) is True


async def test_I05_reconciling_task_cannot_be_manually_cancelled(db, run_id):
    view = await ready_task(db, run_id, 960)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE tasks SET status='reconciling' WHERE id=:task"
        ), {"task": view.task_id})
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(1,'system_owner',NULL,1,'final-owner')
        """))
        version = (await session.execute(text(
            "SELECT state_version FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one()
    with pytest.raises(ValueError, match="cannot cancel"):
        await ControlOperations(db).cancel(
            Principal(1, "owner", "session"), str(view.task_id), version,
            "final-cancel-0001", "external result must be reconciled",
        )


async def test_I06_invalid_artifact_sha_is_rejected_before_terminal_writes(db, run_id):
    view, lease = await claimed_task(db, run_id, 970)
    with pytest.raises(ValueError, match="SHA-256"):
        await ClaimService(db).complete(
            lease, {"ok": True}, artifacts=({
                "type": "docx", "path": "bad.docx", "sha256": "not-a-sha", "source": "test",
            },), usage=usage(),
        )
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one() == "leased"
        assert (await session.execute(text("SELECT count(*) FROM artifacts"))).scalar_one() == 0


async def test_I07_denied_control_operation_persists_durable_audit(db, run_id):
    view = await ready_task(db, run_id, 980)
    principal = Principal(77, "unprivileged", "session")
    with pytest.raises(AuthorizationDenied):
        await ControlOperations(db).pause(
            principal, str(view.task_id), 2, "final-denied-0001", "must be audited",
        )
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT action,result,actor,request_id FROM audit_events
            WHERE action='task.pause' AND result='denied'
        """))).mappings().one()
    assert row == {
        "action": "task.pause", "result": "denied", "actor": "77",
        "request_id": "final-denied-0001",
    }


async def test_I08_attempt_creation_persists_authorization_audit_and_outbox_atomically(db, run_id):
    from agent_control.deployment_approval import DeploymentApprovalService
    from agent_control.deployment_contracts import DeploymentPlan, DeploymentStep, plan_hash
    from agent_control.deployment_executor import DeploymentExecutor

    plan = DeploymentPlan(
        run_id=run_id, environment="staging", merge_commit="d" * 40,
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
            VALUES(1,'production_approver',1,:run,'staging',1,'final-approver-role')
        """), {"run": run_id})
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})
    approvals = DeploymentApprovalService(db)
    approval = await approvals.approve(
        Principal(1, "approver", "session"), plan, token,
        approvals.present(plan).confirmation, "final-approval-0001",
    )
    digest = plan_hash(plan)
    attempt = await DeploymentExecutor._new_attempt(db, approval.id, plan, digest)
    async with db.session() as session:
        audit_count = (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='deployment.authorized' "
            "AND resource_id=:attempt"
        ), {"attempt": str(attempt)})).scalar_one()
        outbox_count = (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='deployment.authorized' "
            "AND aggregate_id=:attempt"
        ), {"attempt": str(attempt)})).scalar_one()
    assert audit_count == 1
    assert outbox_count == 1
