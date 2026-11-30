"""Regressions for the remaining findings in final-workspace-review.md."""

import asyncio
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from agent_control.audit import verify_chain
from agent_control.claims import ClaimService
from agent_control.config import ControlSettings
from agent_control.db import Database
from agent_control.deployment_executor import DeploymentExecutor
from agent_control.drivers.dry_run import DryRunDriver
from agent_control.emergency_stop import EmergencyStopService
from agent_control.environment_locks import EnvironmentLockService
from agent_control.lease_supervisor import LeaseSupervisor
from agent_control.merge_reconciler import (
    MergeReconciler,
    sync_zhuchuang_merge,
)
from agent_control.operations import ControlOperations
from agent_control.rbac import Principal
from agent_control.scheduler import Scheduler
from agent_control.tasks import TaskService
from scripts.agent_control_readiness import (
    EXPECTED_ALEMBIC_HEAD,
    _CONTROL_TABLES,
    _database_facts,
)
from test_claims import _wait_for_upsert_lock_or_completion
from test_deployment_executor import (
    approve_plan,
    make_plan,
    make_registry,
)
from test_github_client import (
    HEAD_SHA,
    NUMBER,
    REPOSITORY,
    fetch_snapshot,
    github_payloads,
    make_transport,
)
import contextlib


@pytest.fixture(autouse=True)
async def clean_workspace_state(db, monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL", os.environ["AGENT_CONTROL_TEST_DATABASE_URL"],
    )
    monkeypatch.delenv("AGENT_PRODUCTION_EXECUTION_ENABLED", raising=False)
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,external_call_fences,merge_gate_facts,
                     deployment_step_evidence,environment_locks,deployment_attempts,
                     deployment_approvals,deployment_plans,role_grants,reauth_tickets,
                     quota_reservations,quota_accounts,emergency_stops,control_requests,
                     notification_inbox,notification_deliveries,notification_subscriptions
        """))
    yield


def _owner(db):
    return ControlOperations(db)


async def _ready_task(db, run_id, issue):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1,
        issue_number=issue,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": f"workspace review {issue}"},
        created_by="workspace-review",
    )
    await service.mark_ready(view.task_id)
    return view


async def _grant_owner(db):
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(1,'system_owner',NULL,1,:request)
        """), {"request": "workspace-owner-" + uuid4().hex})


@pytest.mark.postgres
async def test_I01_resume_without_paused_attempt_is_ready_and_claimable(db, run_id):
    view = await _ready_task(db, run_id, 1101)
    await _grant_owner(db)
    principal = Principal(1, "owner", "session")
    operations = _owner(db)
    async with db.session() as session:
        version = (await session.execute(text(
            "SELECT state_version FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one()
    paused = await operations.pause(
        principal, str(view.task_id), version, "workspace-pause-1101", "test",
    )
    resumed = await operations.resume(
        principal, str(view.task_id), paused["version"], "workspace-resume-1101", "test",
    )

    assert resumed["status"] == "ready"
    lease = await ClaimService(db).claim("resumed-worker", {"develop"})
    assert lease is not None
    assert lease.task_id == view.task_id


@pytest.mark.postgres
@pytest.mark.parametrize("scope_type,scope_key", [
    ("global", "all"),
    ("repository", "1"),
])
async def test_I02_claim_fails_closed_for_global_and_repository_stops(
    db, run_id, scope_type, scope_key,
):
    view = await _ready_task(db, run_id, 1110 if scope_type == "global" else 1111)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES(:scope,:key,true,'workspace stop','operator')
        """), {"scope": scope_type, "key": scope_key})

    assert await ClaimService(db).claim("stopped-worker", {"develop"}) is None
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one() == "ready"
        assert (await session.execute(text(
            "SELECT count(*) FROM task_attempts WHERE task_id=:task"
        ), {"task": view.task_id})).scalar_one() == 0
        await session.execute(text(
            "UPDATE emergency_stops SET enabled=false"
        ))

    lease = await ClaimService(db).claim("resumed-worker", {"develop"})
    assert lease is not None and lease.task_id == view.task_id


@pytest.mark.postgres
async def test_I02_unrelated_repository_stop_does_not_block_claim(db, run_id):
    await _ready_task(db, run_id, 1112)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES('repository','2',true,'other repository','operator')
        """))
    assert await ClaimService(db).claim("other-repository-worker", {"develop"}) is not None


@pytest.mark.postgres
async def test_I04_acquired_scheduler_rechecks_leadership_before_recovery(db, run_id):
    view = await _ready_task(db, run_id, 1120)
    lease = await ClaimService(db).claim("expired-worker", {"develop"})
    assert lease is not None
    now = datetime.now(UTC)
    scheduler = Scheduler(db, "original-leader")
    assert await scheduler.acquire_leadership(now) is not None
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:attempt"
        ), {"attempt": lease.attempt_id})
        await session.execute(text("""
            UPDATE scheduler_leases
            SET owner_id='replacement-leader',fencing_token=fencing_token+1,
                expires_at=:expires
            WHERE lease_name='primary'
        """), {"expires": now + timedelta(minutes=5)})

    report = await scheduler.recover_expired(now + timedelta(seconds=1))

    assert report.retry_wait == report.reconciling == report.failed == 0
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:task"
        ), {"task": view.task_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:attempt"
        ), {"attempt": lease.attempt_id})).scalar_one() == "leased"


@pytest.mark.postgres
async def test_I10_synchronous_driver_yields_for_environment_lease_renewal(
    db, run_id, monkeypatch,
):
    import agent_control.deployment_executor as executor_module

    plan = make_plan(run_id)
    approval = await approve_plan(db, run_id, plan)
    started = threading.Event()
    release = threading.Event()
    renewed = asyncio.Event()
    original_renew = EnvironmentLockService.renew

    class BlockingDriver(DryRunDriver):
        def execute(self, step, context):
            started.set()
            if not release.wait(10):
                raise RuntimeError("test driver was not released")
            return super().execute(step, context)

    async def observed_renew(self, lease):
        result = await original_renew(self, lease)
        renewed.set()
        return result

    class FastSupervisor(LeaseSupervisor):
        def __init__(self):
            super().__init__(interval_seconds=0.01)

    monkeypatch.setattr(EnvironmentLockService, "renew", observed_renew)
    monkeypatch.setattr(executor_module, "LeaseSupervisor", FastSupervisor, raising=False)
    execution = asyncio.create_task(DeploymentExecutor.execute(
        approval.id, plan, make_registry(BlockingDriver()),
    ))
    try:
        assert await asyncio.to_thread(started.wait, 2) is True
        await asyncio.wait_for(renewed.wait(), timeout=1)
    finally:
        release.set()
        result = await asyncio.wait_for(execution, timeout=10)
    assert result.status == "validated"


@pytest.mark.postgres
async def test_I10_lease_renewal_failure_blocks_before_driver_evidence_commit(
    db, run_id, monkeypatch,
):
    import agent_control.deployment_executor as executor_module

    plan = make_plan(run_id)
    approval = await approve_plan(db, run_id, plan)
    started = threading.Event()
    release = threading.Event()
    renewal_failed = asyncio.Event()

    class BlockingDriver(DryRunDriver):
        def execute(self, step, context):
            started.set()
            if not release.wait(10):
                raise RuntimeError("test driver was not released")
            return super().execute(step, context)

    async def failed_renew(self, lease):
        renewal_failed.set()
        return False

    class FastSupervisor(LeaseSupervisor):
        def __init__(self):
            super().__init__(interval_seconds=0.01)

    monkeypatch.setattr(EnvironmentLockService, "renew", failed_renew)
    monkeypatch.setattr(executor_module, "LeaseSupervisor", FastSupervisor, raising=False)
    execution = asyncio.create_task(DeploymentExecutor.execute(
        approval.id, plan, make_registry(BlockingDriver()),
    ))
    try:
        assert await asyncio.to_thread(started.wait, 2) is True
        await asyncio.wait_for(renewal_failed.wait(), timeout=1)
    finally:
        release.set()
        result = await asyncio.wait_for(execution, timeout=10)

    assert result.status == "blocked"
    async with db.session() as session:
        attempt = (await session.execute(text(
            "SELECT * FROM deployment_attempts WHERE approval_id=:approval"
        ), {"approval": approval.id})).mappings().one()
        assert attempt["status"] == "blocked"
        assert attempt["evidence_json"]["reason"] == "stale_fencing"
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_step_evidence WHERE attempt_id=:attempt"
        ), {"attempt": attempt["id"]})).scalar_one() == 0


def _sync_result(run_id, number, commit, repository):
    return {
        "run_id": run_id,
        "development": {
            "merge_commit": commit,
            "pull_requests": [{
                "number": number,
                "url": f"https://github.com/{repository}/pull/{number}",
                "state": "closed",
                "merged": True,
            }],
        },
        "authorization": {
            "merge": {"run_id": run_id, "scope": f"PR #{number}", "confirmed": True},
        },
    }


def test_I13_sync_uses_trusted_repository_canonical_url(tmp_path, monkeypatch):
    run_dir = tmp_path / "isolated-run"
    run_dir.mkdir()
    repository = "isolated-owner/isolated-repo"
    commit = "c" * 40
    captured = {}

    def fake_sync(directory, update_path):
        captured.update(json.loads(Path(update_path).read_text(encoding="utf-8")))
        return _sync_result("isolated-run", NUMBER, commit, repository)

    monkeypatch.setattr(
        "agent_control.merge_reconciler._load_zhuchuang_sync_run", lambda: fake_sync,
    )
    sync_zhuchuang_merge(run_dir, "isolated-run", NUMBER, commit, repository)

    assert captured["pull_requests"][0]["url"] == (
        f"https://github.com/{repository}/pull/{NUMBER}"
    )


def test_I13_sync_result_with_wrong_repository_url_is_rejected():
    commit = "c" * 40
    result = _sync_result("run-1", NUMBER, commit, "attacker/repository")
    with pytest.raises(ValueError, match="pull request"):
        MergeReconciler._verified_sync_result(
            result, "run-1", NUMBER, commit, "trusted/repository",
        )


@pytest.mark.parametrize("alert_state", ["open", "triaged", "unknown"])
async def test_I14_enabled_scanning_with_unresolved_or_unknown_alerts_fails_closed(alert_state):
    payloads = github_payloads()
    payloads[f"/repos/{REPOSITORY}/secret-scanning/alerts"] = [{
        "number": 7,
        "state": alert_state,
        "locations_url": (
            f"https://api.github.test/repos/{REPOSITORY}/secret-scanning/alerts/7/locations"
        ),
    }]
    payloads[f"/repos/{REPOSITORY}/secret-scanning/alerts/7/locations"] = [{
        "type": "commit",
        "details": {"commit_sha": HEAD_SHA},
    }]

    snapshot = await fetch_snapshot(make_transport(payloads))

    assert snapshot.secret_scan != "passed"


async def test_I14_enabled_scanning_requires_alert_endpoint_not_just_configuration():
    payloads = github_payloads()
    del payloads[f"/repos/{REPOSITORY}/secret-scanning/alerts"]
    requests = []

    with pytest.raises(ValueError, match="secret scanning"):
        await fetch_snapshot(make_transport(payloads, requests=requests))

    assert any(
        request.url.path == f"/repos/{REPOSITORY}/secret-scanning/alerts"
        for request in requests
    )


async def test_I14_open_alert_without_current_head_binding_fails_closed():
    payloads = github_payloads()
    payloads[f"/repos/{REPOSITORY}/secret-scanning/alerts"] = [{
        "number": 7,
        "state": "open",
    }]

    with pytest.raises(ValueError, match="secret scanning"):
        await fetch_snapshot(make_transport(payloads))


async def test_M01_audit_verification_uses_streaming_cursor_not_full_table_materialization():
    class StreamingResult:
        def mappings(self):
            return self

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class StreamingSession:
        def __init__(self):
            self.streamed = False

        async def execute(self, *_args, **_kwargs):
            raise AssertionError("verify_chain materialized the complete audit table")

        async def stream(self, statement):
            assert "ORDER BY sequence" in str(statement)
            self.streamed = True
            return StreamingResult()

    session = StreamingSession()
    assert await verify_chain(session) is True
    assert session.streamed is True


async def test_M02_stop_database_failure_is_unavailable_not_a_confirmed_stop():
    class BrokenDatabase:
        def session(self):
            raise RuntimeError("database unavailable")

    assert await EmergencyStopService(BrokenDatabase()).is_stopped(1) is None


@pytest.mark.postgres
async def test_M03_direct_concurrent_upserts_preserve_revision_and_audit_invariants(db, run_id):
    service = TaskService(db)

    async def upsert(body):
        return await service.upsert_revision(
            repository_id=1,
            issue_number=1130,
            task_type="develop",
            run_id=run_id,
            input_payload={"body": body},
            created_by="concurrent-workspace-review",
        )

    first, second = await asyncio.gather(upsert("A"), upsert("B"))
    assert first.task_id == second.task_id
    assert {first.revision, second.revision} == {1, 2}
    assert first.created is second.created is True
    async with db.session() as session:
        revisions = (await session.execute(text(
            "SELECT revision,previous_revision_id FROM task_revisions "
            "WHERE task_id=:task ORDER BY revision"
        ), {"task": first.task_id})).mappings().all()
        assert len(revisions) == 2
        assert revisions[0]["previous_revision_id"] is None
        assert revisions[1]["previous_revision_id"] is not None
        assert await verify_chain(session) is True


@pytest.mark.postgres
async def test_M04_lock_observer_ignores_unrelated_database_lock_waits(db):
    lock_key = 987654321
    waiter_started = asyncio.Event()

    async with db.session() as holder:
        await holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})

        async def unrelated_waiter():
            async with db.session() as waiting:
                waiter_started.set()
                await waiting.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key},
                )

        waiting_task = asyncio.create_task(unrelated_waiter())
        await asyncio.wait_for(waiter_started.wait(), timeout=1)
        target_task = asyncio.create_task(asyncio.sleep(0.1, result="done"))
        try:
            # An unrelated advisory-lock wait must not be reported as the target upsert.
            assert await _wait_for_upsert_lock_or_completion(
                db, target_task, application_name="test-upsert-lock-target",
            ) == "completed"
        finally:
            waiting_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting_task


@pytest.mark.postgres
@pytest.mark.parametrize("failure_stage", ["attempt_insert", "consumed_by_attempt"])
async def test_M05_attempt_creation_failures_roll_back_consume_and_allow_reuse(
    db, run_id, monkeypatch, failure_stage,
):
    plan = make_plan(run_id)
    approval = await approve_plan(db, run_id, plan)
    original = AsyncSession.execute

    async def inject(self, statement, parameters=None, **kwargs):
        normalized = " ".join(str(statement).split())
        attempt_insert = "INSERT INTO deployment_attempts" in normalized
        back_reference = (
            "UPDATE deployment_approvals SET consumed_by_attempt" in normalized
        )
        if (failure_stage == "attempt_insert" and attempt_insert) or (
            failure_stage == "consumed_by_attempt" and back_reference
        ):
            raise RuntimeError("controlled deployment write failure")
        return await original(self, statement, parameters, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", inject)
    with pytest.raises(RuntimeError, match="controlled deployment"):
        await DeploymentExecutor._new_attempt(db, approval.id, plan, "a" * 64)

    async with db.session() as session:
        stored = (await session.execute(text(
            "SELECT consumed_at,consumed_by_attempt FROM deployment_approvals WHERE id=:approval"
        ), {"approval": approval.id})).mappings().one()
        assert stored["consumed_at"] is None
        assert stored["consumed_by_attempt"] is None
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_attempts WHERE approval_id=:approval"
        ), {"approval": approval.id})).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='deployment.authorized'"
        ))).scalar_one() == 0

    monkeypatch.setattr(AsyncSession, "execute", original)
    attempt = await DeploymentExecutor._new_attempt(db, approval.id, plan, "a" * 64)
    assert attempt is not None


def test_C02_readiness_targets_current_schema_and_all_security_tables():
    assert EXPECTED_ALEMBIC_HEAD == "20261129_10"
    assert {
        "merge_gate_facts", "external_call_fences", "deployment_execution_requests",
    }.issubset(_CONTROL_TABLES)


def test_C02_compose_initializes_separate_non_superuser_login_identity():
    root = Path(__file__).resolve().parents[4]
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "AGENT_CONTROL_SERVICE_PASSWORD" in compose
    assert "01-agent-control-login.sh" in compose
    assert "AGENT_CONTROL_DATABASE_URL" in compose


@pytest.mark.postgres
async def test_C02_login_role_membership_and_real_least_privilege_core_workflow(db, run_id):
    password = secrets.token_urlsafe(32)
    async with db.session() as session:
        role = (await session.execute(text("""
            SELECT rolcanlogin,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication
            FROM pg_roles WHERE rolname='agent_control_service'
        """))).mappings().one_or_none()
        assert role is not None, "agent_control_service login role is missing"
        assert role["rolcanlogin"] is True
        assert not any(value for key, value in role.items() if key != "rolcanlogin")
        memberships = (await session.execute(text("""
            SELECT
              pg_has_role('agent_control_service','agent_control_app','MEMBER') app,
              pg_has_role('agent_control_service','agent_control_runtime','MEMBER') runtime,
              pg_has_role('agent_control_service','agent_control_recovery','MEMBER') recovery
        """))).mappings().one()
        assert all(memberships.values())
        statement = (await session.execute(text(
            "SELECT format('ALTER ROLE agent_control_service PASSWORD %s', "
            "quote_literal(:password))"
        ), {"password": password})).scalar_one()
        await session.execute(text(statement))

    parsed = make_url(os.environ["AGENT_CONTROL_TEST_DATABASE_URL"])
    service_url = parsed.set(username="agent_control_service", password=password)
    service_db = Database(ControlSettings(
        True, False, service_url.render_as_string(hide_password=False),
    ))
    try:
        service_run = "service-" + uuid4().hex
        async with service_db.session() as session:
            await session.execute(text(
                "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,1,'least privilege')"
            ), {"run": service_run})
        service = TaskService(service_db)
        view = await service.upsert_revision(
            repository_id=1,
            issue_number=1140,
            task_type="develop",
            run_id=service_run,
            input_payload={"body": "real login role"},
            created_by="least-privilege-test",
        )
        await service.mark_ready(view.task_id)
        lease = await ClaimService(service_db).claim("least-privilege-worker", {"develop"})
        assert lease is not None
        assert await ClaimService(service_db).complete(lease, {"ok": True}) is True
        facts = await _database_facts(service_db)
        assert facts["database"] is True
        assert facts["migration_head"] is True
        assert facts["audit_chain"] is True
        assert facts["service_account"] is True
    finally:
        await service_db.dispose()
