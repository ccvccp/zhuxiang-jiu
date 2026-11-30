import hashlib
import json
import os
import secrets
import sys
import types
import uuid
from dataclasses import fields, replace

import pytest
from sqlalchemy import text

from agent_control.audit import AuditService
from agent_control.deployment_approval import DeploymentApprovalService
from agent_control.deployment_contracts import DeploymentPlan, DeploymentStep, plan_hash
from agent_control.deployment_executor import (
    DeploymentExecutor,
    DriverRegistry,
    ExecutionDenied,
)
from agent_control.drivers.base import ExecutionContext, StepEvidence
from agent_control.drivers.dry_run import DryRunDriver
from agent_control.emergency_stop_extensions import EmergencyStopExtensions
from agent_control.environment_locks import EnvironmentLockService, StaleEnvironmentLease
from agent_control.rbac import Principal


pytestmark = pytest.mark.postgres
SHA = "d" * 40
OTHER_SHA = "e" * 40
SECRET = "never-persist-this-executor-secret"


def make_plan(
    run_id,
    *,
    steps=None,
    health_checks=None,
    rollback_steps=None,
    irreversible_steps=(),
):
    return DeploymentPlan(
        run_id=run_id,
        environment="staging",
        merge_commit=SHA,
        steps=steps or (
            DeploymentStep("service.prepare", "dry-run", {"service": "web"}, True),
            DeploymentStep("service.deploy", "dry-run", {"service": "web"}, True),
        ),
        health_checks=health_checks or (
            DeploymentStep("service.health", "dry-run", {"path": "/api/health"}, False),
        ),
        rollback_steps=rollback_steps if rollback_steps is not None else (
            DeploymentStep("service.prepare.rollback", "dry-run", {"service": "web"}, True),
            DeploymentStep("service.deploy.rollback", "dry-run", {"service": "web"}, True),
        ),
        irreversible_steps=irreversible_steps,
        expected_revision=3,
    )


@pytest.fixture(autouse=True)
async def executor_state(db, monkeypatch):
    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL", os.environ["AGENT_CONTROL_TEST_DATABASE_URL"],
    )
    monkeypatch.delenv("AGENT_PRODUCTION_EXECUTION_ENABLED", raising=False)
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,deployment_step_evidence,environment_locks,
                     deployment_attempts,deployment_approvals,deployment_plans,role_grants,reauth_tickets,
                     emergency_stops,notification_inbox,notification_deliveries,
                     audit_events,notification_outbox
        """))


async def approve_plan(db, run_id, plan):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=3 WHERE run_id=:run"
        ), {"run": run_id})
        await session.execute(text("""
            INSERT INTO role_grants(
              subject_user_id,role,repository_id,run_id,environment,granted_by,request_id
            ) VALUES(1,'production_approver',1,:run,'staging',1,:request)
        """), {"run": run_id, "request": "executor-role-" + uuid.uuid4().hex})
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,now()+interval '5 minutes',true)
        """), {"hash": hashlib.sha256(token.encode("utf-8")).hexdigest()})
    principal = Principal(1, "approver", "session", reauth_token=token)
    service = DeploymentApprovalService(db)
    summary = service.present(plan)
    return await service.approve(
        principal,
        plan,
        token,
        summary.confirmation,
        "executor-approval-" + uuid.uuid4().hex,
    )


@pytest.fixture
async def approved_plan(db, run_id):
    plan = make_plan(run_id)
    return plan, await approve_plan(db, run_id, plan)


async def persisted_attempt(db, approval_id):
    async with db.session() as session:
        return (await session.execute(text("""
            SELECT * FROM deployment_attempts WHERE approval_id=:approval
        """), {"approval": approval_id})).mappings().one_or_none()


def evidence_hash(plan, step_id, result="passed"):
    return hashlib.sha256(
        f"{plan_hash(plan)}:{step_id}:{result}".encode(),
    ).hexdigest()


ARGUMENT_SCHEMAS = {
    "service.prepare": {"service": str},
    "service.deploy": {"service": str},
    "service.health": {"path": str},
    "service.prepare.rollback": {"service": str},
    "service.deploy.rollback": {"service": str},
    "database.migrate": {},
}


def allowed_steps(driver_name="dry-run"):
    return {
        step_id: {"driver": driver_name, "argument_schema": schema}
        for step_id, schema in ARGUMENT_SCHEMAS.items()
    }


def make_registry(driver, driver_name="dry-run", drivers=None):
    registry_drivers = drivers or {driver_name: driver}
    return DriverRegistry(
        registry_drivers, allowed_steps=allowed_steps(driver_name),
    )


def test_execution_context_has_no_secret_fields_and_registry_is_read_only():
    assert tuple(field.name for field in fields(ExecutionContext)) == (
        "run_id", "environment", "merge_commit", "plan_hash", "fencing_token", "lease_lost",
    )
    registry = make_registry(DryRunDriver())
    assert registry["dry-run"] is not None
    assert not hasattr(registry, "register")
    with pytest.raises(TypeError):
        registry["late-driver"] = DryRunDriver()


@pytest.mark.parametrize("arguments", [
    {"command": "rm -rf /"},
    {"nested": {"script": "format C:"}},
    {"executable_path": "/tmp/arbitrary-executable"},
    {"binary": "C:\\tools\\arbitrary.exe"},
])
async def test_command_script_and_executable_arguments_are_denied_before_approval_consumption(
    db, approved_plan, arguments,
):
    plan, approval = approved_plan
    object.__setattr__(plan.steps[0], "arguments", arguments)
    driver = DryRunDriver()
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert driver.execute_calls == []
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


@pytest.mark.parametrize("field,value", [
    ("step_id", "shell"),
    ("step_id", "rm -rf /"),
    ("driver", "shell"),
    ("driver", "unregistered"),
])
async def test_tampered_step_identity_and_unknown_driver_are_denied(
    db, approved_plan, field, value,
):
    plan, approval = approved_plan
    object.__setattr__(plan.steps[0], field, value)
    driver = DryRunDriver()
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert driver.execute_calls == []
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


async def test_disabled_production_rejects_non_dry_run_or_mixed_registries(
    db, approved_plan,
):
    plan, approval = approved_plan
    for registry in (
        make_registry(DryRunDriver(), driver_name="production"),
        make_registry(None, drivers={"dry-run": DryRunDriver(), "production": DryRunDriver()}),
    ):
        with pytest.raises(ExecutionDenied):
            await DeploymentExecutor.execute(approval.id, plan, registry)
    assert await persisted_attempt(db, approval.id) is None


async def test_dry_run_validates_without_production_success_or_zhuchuang_sync(
    db, approved_plan, monkeypatch,
):
    plan, approval = approved_plan
    driver = DryRunDriver()
    sync_calls = []
    fake_sync = types.ModuleType("development_sync")

    def forbidden_sync(*args, **kwargs):
        sync_calls.append((args, kwargs))
        raise AssertionError("dry-run must not synchronize Zhuchuang")

    fake_sync.apply_deployment_update = forbidden_sync
    monkeypatch.setitem(sys.modules, "development_sync", fake_sync)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))

    assert result.status == "validated"
    assert result.plan_hash == plan_hash(plan)
    assert [call.step_id for call in driver.execute_calls] == [
        step.step_id for step in plan.steps
    ]
    assert [call.step_id for call in driver.health_calls] == [
        step.step_id for step in plan.health_checks
    ]
    assert driver.rollback_calls == []
    assert sync_calls == []
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "blocked"
    assert attempt["evidence_json"]["mode"] == "dry-run"
    assert attempt["evidence_json"]["outcome"] == "validated"
    assert attempt["evidence_json"]["production"] is False
    assert attempt["finished_at"] is not None
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM deployment_step_evidence WHERE attempt_id=:id"
        ), {"id": attempt["id"]})).scalar_one() == 3
        actions = (await session.execute(text(
            "SELECT action FROM audit_events WHERE resource_id=:id"
        ), {"id": str(attempt["id"])})).scalars().all()
        outbox = (await session.execute(text(
            "SELECT payload_json FROM notification_outbox"
        ))).scalars().all()
    assert actions.count("deployment.step.before") == 3
    assert actions.count("deployment.step.after") == 3
    assert "deployment.completed" in actions
    assert SECRET not in json.dumps(outbox)


async def test_C01_real_pending_dry_run_request_is_consumed_from_immutable_plan(
    db, approved_plan,
):
    from agent_control.lifespan import _dry_run_handler
    from agent_control.worker import DryRunDeploymentConsumer

    plan, approval = approved_plan
    request_id = "real-dry-run-" + uuid.uuid4().hex
    async with db.session() as session:
        execution_request_id = (await session.execute(text("""
            INSERT INTO deployment_execution_requests(
              approval_id,requested_by,request_id,dry_run,production
            ) VALUES(:approval,1,:request,true,false) RETURNING id
        """), {"approval": approval.id, "request": request_id})).scalar_one()

    consumer = DryRunDeploymentConsumer(db, handler=_dry_run_handler(db))
    assert await consumer.run_once() is True

    async with db.session() as session:
        request = (await session.execute(text("""
            SELECT status,result_json,completed_at FROM deployment_execution_requests
            WHERE id=:id
        """), {"id": execution_request_id})).mappings().one()
        consumed_at = (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one()
    attempt = await persisted_attempt(db, approval.id)
    assert request["status"] == "validated"
    assert request["result_json"] == {"status": "validated"}
    assert request["completed_at"] is not None
    assert consumed_at is not None
    assert attempt["status"] == "blocked"
    assert attempt["evidence_json"]["outcome"] == "validated"
    assert attempt["plan_hash"] == plan_hash(plan)
    assert await consumer.run_once() is False


async def test_wrong_commit_and_replayed_approval_never_start_an_external_step(
    db, approved_plan,
):
    plan, approval = approved_plan
    wrong_commit = replace(plan, merge_commit=OTHER_SHA)
    driver = DryRunDriver()
    result = await DeploymentExecutor.execute(approval.id, wrong_commit, make_registry(driver))
    assert result.status == "blocked"
    assert driver.execute_calls == []
    assert await persisted_attempt(db, approval.id) is None

    first = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert first.status == "validated"
    call_count = len(driver.execute_calls)
    replay = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert replay.status == "blocked"
    assert len(driver.execute_calls) == call_count


async def test_initial_audit_failure_blocks_with_readable_attempt_and_zero_driver_calls(
    db, approved_plan, monkeypatch,
):
    plan, approval = approved_plan
    driver = DryRunDriver()

    async def broken_audit(*args, **kwargs):
        raise RuntimeError("audit storage unavailable " + SECRET)

    monkeypatch.setattr(AuditService, "append", broken_audit)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert driver.execute_calls == []
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "blocked"
    assert attempt["evidence_json"]["reason"] == "audit_unavailable"
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is not None
        serialized = json.dumps(dict(attempt), default=str)
    assert SECRET not in serialized
    assert "audit storage unavailable" not in serialized


async def test_active_environment_conflict_blocks_before_any_driver_call(
    db, approved_plan,
):
    plan, approval = approved_plan
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO environment_locks(
              environment,run_id,deployment_attempt_id,fencing_token,owner_id,expires_at,state
            ) VALUES(
              'staging',:run,NULL,nextval('agent_fencing_seq'),'other-owner',
              now()+interval '5 minutes','held'
            )
        """), {"run": plan.run_id})
    driver = DryRunDriver()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert driver.execute_calls == []
    assert (await persisted_attempt(db, approval.id))["status"] == "blocked"


async def test_stale_fencing_discards_returned_evidence_and_stops_before_next_step(
    db, approved_plan, monkeypatch,
):
    plan, approval = approved_plan
    driver = DryRunDriver()
    original = EnvironmentLockService.assert_current

    async def stale_after_first_execute(self, lease):
        if driver.execute_calls:
            raise StaleEnvironmentLease("environment lease is not current")
        return await original(self, lease)

    monkeypatch.setattr(EnvironmentLockService, "assert_current", stale_after_first_execute)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert len(driver.execute_calls) == 1
    assert driver.health_calls == []
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "blocked"
    assert attempt["evidence_json"]["outcome"] == "blocked"
    assert attempt["evidence_json"]["reason"] == "stale_fencing"
    async with db.session() as session:
        evidence_count = (await session.execute(text("""
            SELECT count(*) FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='execute' AND step_index=0
        """), {"id": attempt["id"]})).scalar_one()
    assert evidence_count == 0


@pytest.mark.parametrize("matching", [True, False])
async def test_evidence_conflict_is_only_idempotent_when_every_field_matches(
    db, approved_plan, monkeypatch, matching,
):
    plan, approval = approved_plan
    driver = DryRunDriver()
    original = EnvironmentLockService.acquire

    async def insert_existing_evidence(self, run_id, environment, owner_id, attempt_id):
        lease = await original(self, run_id, environment, owner_id, attempt_id)
        if lease is not None:
            step = plan.steps[0]
            summary = "dry-run only; no external mutation"
            digest = evidence_hash(plan, step.step_id)
            if not matching:
                digest = "0" * 64
            async with db.session() as session:
                await session.execute(text("""
                    INSERT INTO deployment_step_evidence(
                      attempt_id,step_index,step_id,kind,result,started_at,finished_at,
                      output_summary,evidence_hash
                    ) VALUES(
                      :attempt,0,:step,'execute','passed',now(),now(),:summary,:hash
                    )
                """), {
                    "attempt": attempt_id, "step": step.step_id,
                    "summary": summary, "hash": digest,
                })
        return lease

    monkeypatch.setattr(EnvironmentLockService, "acquire", insert_existing_evidence)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    attempt = await persisted_attempt(db, approval.id)
    async with db.session() as session:
        rows = (await session.execute(text("""
            SELECT * FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='execute' AND step_index=0
        """), {"id": attempt["id"]})).mappings().all()
    assert len(rows) == 1
    if matching:
        assert result.status == "validated"
    else:
        assert result.status == "blocked"
        assert rows[0]["evidence_hash"] == "0" * 64
        assert driver.health_calls == []
        assert driver.rollback_calls == []


async def test_preexisting_emergency_stop_prevents_first_external_step(
    db, approved_plan,
):
    plan, approval = approved_plan
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES('environment','staging',true,'stop before start','operator')
        """))
    driver = DryRunDriver()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert driver.execute_calls == []
    assert (await persisted_attempt(db, approval.id))["status"] == "blocked"


async def test_stop_during_irreversible_action_saves_evidence_and_waits_for_safe_point(
    db, run_id, monkeypatch,
):
    plan = make_plan(
        run_id,
        steps=(DeploymentStep("service.deploy", "dry-run", {}, True),),
        irreversible_steps=(
            DeploymentStep("database.migrate", "dry-run", {}, False, safe_point=False),
        ),
    )
    approval = await approve_plan(db, run_id, plan)
    driver = DryRunDriver()
    original = EmergencyStopExtensions.should_stop_at_safe_point
    inserted = False

    async def stop_after_irreversible(self, lease):
        nonlocal inserted
        if not inserted and any(
            call.step_id == "database.migrate" for call in driver.execute_calls
        ):
            inserted = True
            async with db.session() as session:
                await session.execute(text("""
                    INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
                    VALUES('environment','staging',true,'stop after atomic action','operator')
                """))
        return await original(self, lease)

    monkeypatch.setattr(
        EmergencyStopExtensions, "should_stop_at_safe_point", stop_after_irreversible,
    )
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert [call.step_id for call in driver.execute_calls] == [
        "service.deploy", "database.migrate",
    ]
    assert driver.health_calls == []
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "blocked"
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT result FROM deployment_step_evidence
            WHERE attempt_id=:id AND step_id='database.migrate' AND kind='execute'
        """), {"id": attempt["id"]})).mappings().one()
    assert row["result"] == "passed"


async def test_health_failure_rolls_back_only_approved_reversible_steps_in_reverse(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = DryRunDriver(fail_health=True)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "rolled_back"
    assert [call.step_id for call in driver.rollback_calls] == [
        step.step_id for step in reversed(plan.rollback_steps)
    ]
    assert all(call.plan_hash == result.plan_hash for call in driver.rollback_calls)
    assert (await persisted_attempt(db, approval.id))["status"] == "rolled_back"


async def test_irreversible_rollback_entry_blocks_instead_of_claiming_rolled_back(
    db, run_id,
):
    plan = make_plan(run_id, rollback_steps=(
        DeploymentStep("database.migrate", "dry-run", {}, False),
        DeploymentStep("service.deploy.rollback", "dry-run", {}, True),
    ))
    approval = await approve_plan(db, run_id, plan)
    driver = DryRunDriver(fail_health=True)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "blocked"
    assert [call.step_id for call in driver.rollback_calls] == ["service.deploy.rollback"]
    assert (await persisted_attempt(db, approval.id))["status"] == "blocked"


async def test_rollback_failure_preserves_failed_evidence_and_terminal_failure(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = DryRunDriver(fail_health=True, fail_rollback=True)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "failed"
    assert len(driver.rollback_calls) == 1
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "failed"
    async with db.session() as session:
        evidence = (await session.execute(text("""
            SELECT result FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='rollback'
        """), {"id": attempt["id"]})).mappings().one()
    assert evidence["result"] == "failed"


class SecretOutputDriver(DryRunDriver):
    def execute(self, step, context):
        self._record_call(self.execute_calls, step, context)
        summary = (
            "password=" + SECRET + " token=" + SECRET + " "
            + "https://user:" + SECRET + "@example.invalid " + "x" * 700
        )
        return StepEvidence(
            step.step_id, "passed", summary, evidence_hash_for(context, step.step_id),
        )


def evidence_hash_for(context, step_id, result="passed"):
    return hashlib.sha256(
        f"{context.plan_hash}:{step_id}:{result}".encode(),
    ).hexdigest()


class ExplodingDriver(DryRunDriver):
    def execute(self, step, context):
        self._record_call(self.execute_calls, step, context)
        raise RuntimeError("driver failed with " + SECRET)


@pytest.mark.parametrize("driver_factory", [SecretOutputDriver, ExplodingDriver])
async def test_output_and_exceptions_are_redacted_bounded_and_never_leak_to_audit(
    db, approved_plan, driver_factory,
):
    plan, approval = approved_plan
    driver = driver_factory()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status in {"validated", "failed"}
    attempt = await persisted_attempt(db, approval.id)
    async with db.session() as session:
        summaries = (await session.execute(text(
            "SELECT output_summary FROM deployment_step_evidence WHERE attempt_id=:id"
        ), {"id": attempt["id"]})).scalars().all()
        audit_rows = (await session.execute(text("""
            SELECT payload_json,reason FROM audit_events WHERE resource_id=:id
        """), {"id": str(attempt["id"])})).all()
        outbox_rows = (await session.execute(text(
            "SELECT payload_json FROM notification_outbox"
        ))).scalars().all()
    serialized = json.dumps(
        [list(summaries), audit_rows, outbox_rows, dict(attempt)],
        default=str,
    )
    assert SECRET not in serialized
    assert "driver failed with" not in serialized
    assert all(len(summary) <= 500 for summary in summaries)


async def test_caller_cannot_mutate_the_approved_plan_after_entry_validation(
    db, approved_plan, monkeypatch,
):
    plan, approval = approved_plan
    original = AuditService.append
    mutated = False

    async def mutate_after_consume(self, session, **kwargs):
        nonlocal mutated
        if kwargs.get("action") == "deployment.authorized" and not mutated:
            mutated = True
            object.__setattr__(plan.steps[0], "step_id", "attacker.step")
            plan.steps[0].arguments["service"] = "attacker"
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "append", mutate_after_consume)
    driver = DryRunDriver()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "validated"
    assert result.plan_hash == plan_hash(make_plan(plan.run_id))
    assert [call.step_id for call in driver.execute_calls] == [
        "service.prepare", "service.deploy",
    ]
    assert driver.execute_calls[0].step.arguments["service"] == "web"


class MutatingDriver(DryRunDriver):
    def execute(self, step, context):
        self._record_call(self.execute_calls, step, context)
        item = self._evidence(step, context, "passed")
        object.__setattr__(step, "step_id", "driver.mutated")
        step.arguments["service"] = "driver-mutated"
        return item


async def test_driver_receives_a_detached_step_and_cannot_mutate_later_plan_steps(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = MutatingDriver()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "validated"
    attempt = await persisted_attempt(db, approval.id)
    async with db.session() as session:
        identities = (await session.execute(text("""
            SELECT step_id FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='execute' ORDER BY step_index
        """), {"id": attempt["id"]})).scalars().all()
    assert identities == ["service.prepare", "service.deploy"]


async def test_dry_run_driver_can_never_be_enabled_as_a_production_driver(
    db, run_id, monkeypatch,
):
    plan = make_plan(run_id)
    for field in ("steps", "health_checks", "rollback_steps", "irreversible_steps"):
        plan = replace(plan, **{
            field: tuple(
                replace(step, driver="production") for step in getattr(plan, field)
            ),
        })
    approval = await approve_plan(db, run_id, plan)
    monkeypatch.setenv("AGENT_PRODUCTION_EXECUTION_ENABLED", "true")
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(
            approval.id,
            plan,
            make_registry(DryRunDriver(), driver_name="production"),
        )
    assert await persisted_attempt(db, approval.id) is None


class HealthExceptionDriver(DryRunDriver):
    def health(self, step, context):
        self._record_call(self.health_calls, step, context)
        raise RuntimeError("health failed with " + SECRET)


async def test_health_exception_uses_approved_reverse_rollback_and_sanitized_evidence(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = HealthExceptionDriver()
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "rolled_back"
    assert [call.step_id for call in driver.rollback_calls] == [
        step.step_id for step in reversed(plan.rollback_steps)
    ]
    attempt = await persisted_attempt(db, approval.id)
    async with db.session() as session:
        health = (await session.execute(text("""
            SELECT result,output_summary FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='health'
        """), {"id": attempt["id"]})).mappings().one()
        audit_payloads = (await session.execute(text(
            "SELECT payload_json FROM audit_events WHERE resource_id=:id"
        ), {"id": str(attempt["id"])})).scalars().all()
    assert health["result"] == "failed"
    assert SECRET not in json.dumps([dict(health), audit_payloads], default=str)


class RollbackExceptionDriver(DryRunDriver):
    def rollback(self, step, context):
        self._record_call(self.rollback_calls, step, context)
        raise RuntimeError("rollback failed with " + SECRET)


async def test_rollback_exception_stops_later_rollbacks_and_preserves_failed_evidence(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = RollbackExceptionDriver(fail_health=True)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status == "failed"
    assert len(driver.rollback_calls) == 1
    attempt = await persisted_attempt(db, approval.id)
    async with db.session() as session:
        rows = (await session.execute(text("""
            SELECT result,output_summary FROM deployment_step_evidence
            WHERE attempt_id=:id AND kind='rollback'
        """), {"id": attempt["id"]})).mappings().all()
    assert len(rows) == 1 and rows[0]["result"] == "failed"
    assert SECRET not in json.dumps([dict(row) for row in rows])


async def test_health_failure_with_executed_steps_and_empty_rollback_is_blocked(
    db, run_id,
):
    plan = make_plan(run_id, rollback_steps=())
    approval = await approve_plan(db, run_id, plan)
    driver = DryRunDriver(fail_health=True)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert result.status in {"blocked", "failed"}
    assert len(driver.execute_calls) == len(plan.steps)
    assert driver.rollback_calls == []
    assert (await persisted_attempt(db, approval.id))["status"] in {"blocked", "failed"}


async def test_plain_mapping_is_not_a_trusted_execution_registry(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = DryRunDriver()
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, {"dry-run": driver})
    assert driver.execute_calls == []
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


class ImpostorDriver:
    def __init__(self):
        self.delegate = DryRunDriver()
        self.execute_calls = self.delegate.execute_calls

    def execute(self, step, context):
        return self.delegate.execute(step, context)

    def health(self, step, context):
        return self.delegate.health(step, context)

    def rollback(self, step, context):
        return self.delegate.rollback(step, context)


async def test_dry_run_key_cannot_disguise_a_non_dry_run_driver(
    db, approved_plan,
):
    plan, approval = approved_plan
    driver = ImpostorDriver()
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    assert driver.execute_calls == []
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


@pytest.mark.parametrize("arguments", [
    {"scriptPath": "/tmp/arbitrary.sh"},
    {"executablePath": "/tmp/arbitrary"},
    {"commandLine": "rm -rf /"},
])
async def test_camel_case_executable_arguments_are_denied_before_consume(
    db, approved_plan, arguments,
):
    plan, approval = approved_plan
    object.__setattr__(plan.steps[0], "arguments", arguments)
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, make_registry(DryRunDriver()))
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


async def test_syntactically_valid_unknown_step_is_outside_startup_allowlist(
    db, approved_plan,
):
    plan, approval = approved_plan
    object.__setattr__(plan.steps[0], "step_id", "unknown.step")
    with pytest.raises(ExecutionDenied):
        await DeploymentExecutor.execute(approval.id, plan, make_registry(DryRunDriver()))
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT consumed_at FROM deployment_approvals WHERE id=:id"
        ), {"id": approval.id})).scalar_one() is None


def is_terminal_update(statement):
    normalized = " ".join(str(statement).split())
    return "UPDATE deployment_attempts" in normalized and "finished_at=now()" in normalized


def assert_degraded_terminal(result, attempt):
    assert result.status in {"blocked", "failed"}
    assert attempt["status"] not in {"succeeded", "rolled_back"}
    assert attempt["evidence_json"].get("outcome") not in {
        "validated", "succeeded", "rolled_back",
    }


async def test_zero_row_terminal_update_cannot_return_validated(
    db, approved_plan, monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession

    plan, approval = approved_plan
    original = AsyncSession.execute

    class ZeroRows:
        def scalar_one_or_none(self):
            return None

        def scalars(self):
            return self

        def all(self):
            return []

    async def zero_terminal_rows(self, statement, parameters=None, **kwargs):
        if is_terminal_update(statement):
            return ZeroRows()
        return await original(self, statement, parameters, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", zero_terminal_rows)
    result = await DeploymentExecutor.execute(
        approval.id, plan, make_registry(DryRunDriver()),
    )
    assert_degraded_terminal(result, await persisted_attempt(db, approval.id))


async def test_terminal_database_exception_cannot_return_validated(
    db, approved_plan, monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession

    plan, approval = approved_plan
    original = AsyncSession.execute

    async def broken_terminal(self, statement, parameters=None, **kwargs):
        if is_terminal_update(statement):
            raise RuntimeError("terminal database failure " + SECRET)
        return await original(self, statement, parameters, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", broken_terminal)
    result = await DeploymentExecutor.execute(
        approval.id, plan, make_registry(DryRunDriver()),
    )
    attempt = await persisted_attempt(db, approval.id)
    assert_degraded_terminal(result, attempt)
    assert SECRET not in json.dumps(dict(attempt), default=str)


@pytest.mark.parametrize("fail_health", [False, True])
async def test_completion_audit_failure_degrades_validated_and_rolled_back(
    db, approved_plan, monkeypatch, fail_health,
):
    plan, approval = approved_plan
    original = AuditService.append

    async def broken_completion(self, session, **kwargs):
        if kwargs.get("action") == "deployment.completed":
            raise RuntimeError("completion audit failure " + SECRET)
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "append", broken_completion)
    driver = DryRunDriver(fail_health=fail_health)
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))
    attempt = await persisted_attempt(db, approval.id)
    assert_degraded_terminal(result, attempt)
    async with db.session() as session:
        payloads = (await session.execute(text(
            "SELECT payload_json FROM audit_events WHERE resource_id=:id"
        ), {"id": str(attempt["id"])})).scalars().all()
    assert SECRET not in json.dumps(payloads, default=str)


def _lease_loss_context():
    return ExecutionContext("run", "staging", SHA, "f" * 64, 1)


async def test_I10_supervisor_signals_thread_safe_lease_loss_to_cooperative_driver():
    import asyncio
    from agent_control.drivers.base import LeaseLost
    from agent_control.lease_supervisor import LeaseSupervisor

    context = _lease_loss_context()

    class LostProvider:
        async def renew(self, lease):
            return False

    supervisor = LeaseSupervisor(
        interval_seconds=0.01,
        on_lease_lost=context.lease_lost.set,
    )
    supervisor.add(LostProvider(), object())
    await supervisor.start()
    try:
        assert await asyncio.to_thread(context.lease_lost.wait, 1) is True
    finally:
        await supervisor.stop()
    with pytest.raises(LeaseLost):
        context.raise_if_lease_lost()


def test_I10_dry_run_driver_checks_lease_before_every_side_effect_boundary():
    from agent_control.drivers.base import LeaseLost

    context = _lease_loss_context()
    context.lease_lost.set()
    driver = DryRunDriver()
    step = DeploymentStep("service.prepare", "dry-run", {"service": "web"}, True)
    with pytest.raises(LeaseLost):
        driver.execute(step, context)
    with pytest.raises(LeaseLost):
        driver.health(step, context)
    with pytest.raises(LeaseLost):
        driver.rollback(step, context)
    assert driver.execute_calls == []
    assert driver.health_calls == []
    assert driver.rollback_calls == []



@pytest.mark.parametrize("lost_kind", ["execute", "health", "rollback"])
async def test_I10_lease_takeover_after_assert_before_insert_writes_zero_evidence(
    db, approved_plan, monkeypatch, lost_kind,
):
    plan, approval = approved_plan
    driver = DryRunDriver(fail_health=lost_kind == "rollback")
    original_record = DeploymentExecutor.__dict__["_record_evidence"].__func__
    invalidated = []

    async def lose_lease_before_record(
        db, attempt, step, kind, index, item, started_at, *extra,
    ):
        if kind == lost_kind and not invalidated:
            invalidated.append(kind)
            async with db.session() as session:
                await session.execute(text("""
                    UPDATE environment_locks
                    SET deployment_attempt_id=NULL,owner_id='takeover-owner',
                        fencing_token=nextval('agent_fencing_seq'),
                        expires_at=now()+interval '5 minutes',state='held'
                    WHERE environment='staging' AND deployment_attempt_id=:attempt
                """), {"attempt": attempt})
        return await original_record(
            db, attempt, step, kind, index, item, started_at, *extra,
        )

    monkeypatch.setattr(
        DeploymentExecutor, "_record_evidence", staticmethod(lose_lease_before_record),
    )
    result = await DeploymentExecutor.execute(approval.id, plan, make_registry(driver))

    assert invalidated == [lost_kind]
    assert result.status == "blocked"
    attempt = await persisted_attempt(db, approval.id)
    assert attempt["status"] == "blocked"
    assert attempt["evidence_json"]["reason"] == "stale_fencing"
    async with db.session() as session:
        evidence_count = (await session.execute(text("""
            SELECT count(*) FROM deployment_step_evidence
            WHERE attempt_id=:attempt AND kind=:kind
        """), {"attempt": attempt["id"], "kind": lost_kind})).scalar_one()
    assert evidence_count == 0
