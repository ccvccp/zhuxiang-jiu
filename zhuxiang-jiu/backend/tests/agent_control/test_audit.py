import pytest
from sqlalchemy import text

from agent_control.audit import AuditService, verify_chain
from datetime import UTC

pytestmark = pytest.mark.postgres


async def test_audit_chain_detects_tampering_and_outbox_shares_transaction(db):
    service = AuditService()
    async with db.session() as session:
        await service.append(
            session,
            actor="owner",
            action="task.ready",
            resource_type="task",
            resource_id="1",
            request_id="req-1",
            result="allowed",
            after={"status": "ready"},
        )
        await service.emit(
            session,
            topic="task.ready",
            aggregate_id="1",
            payload={"status": "ready"},
        )
        await service.append(
            session,
            actor="owner",
            action="task.claimed",
            resource_type="task",
            resource_id="1",
            request_id="req-2",
            result="allowed",
        )
        assert await verify_chain(session) is True
        count = (await session.execute(
            text("SELECT count(*) FROM notification_outbox")
        )).scalar_one()
        assert count == 1
    async with db.session() as session:
        await session.execute(
            text("UPDATE audit_events SET reason='tampered' WHERE sequence=(SELECT min(sequence) FROM audit_events)")
        )
        assert await verify_chain(session) is False


async def _ready_task(db, run_id, issue=100):
    from agent_control.tasks import TaskService

    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1,
        issue_number=issue,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "audit"},
        created_by="owner",
    )
    await service.mark_ready(view.task_id)
    return view


async def test_task_and_claim_transitions_write_matching_audit_and_outbox(db, run_id):
    from agent_control.claims import ClaimService
    from agent_control.tasks import TaskService

    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1,
        issue_number=101,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "audit"},
        created_by="owner",
    )
    await service.mark_ready(view.task_id)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    await ClaimService(db).heartbeat(lease)
    await ClaimService(db).complete(lease, {"summary": "done"})

    async with db.session() as session:
        actions = (await session.execute(text(
            "SELECT action FROM audit_events ORDER BY sequence"
        ))).scalars().all()
        topics = (await session.execute(text(
            "SELECT topic FROM notification_outbox ORDER BY created_at,event_id"
        ))).scalars().all()
        assert actions == [
            "task.revision_created", "task.ready", "task.claimed",
            "task.running", "task.succeeded",
        ]
        assert sorted(topics) == sorted(actions)
        assert await verify_chain(session) is True


@pytest.mark.parametrize("retryable,target", [(True, "retry_wait"), (False, "failed")])
async def test_fail_transition_writes_audit_and_outbox(db, run_id, retryable, target):
    from agent_control.claims import ClaimService

    await _ready_task(db, run_id, 102 if retryable else 103)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    await ClaimService(db).fail(lease, "failure", retryable)

    async with db.session() as session:
        action = f"task.{target}"
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action=:action"
        ), {"action": action})).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic=:action"
        ), {"action": action})).scalar_one() == 1
        assert await verify_chain(session) is True


@pytest.mark.parametrize("external,target", [(False, "retry_wait"), (True, "reconciling")])
async def test_recovery_transition_writes_audit_and_outbox(
    db, run_id, external, target,
):
    from datetime import datetime, timezone

    from agent_control.claims import ClaimService
    from agent_control.scheduler import Scheduler

    view = await _ready_task(db, run_id, 104 if external else 105)
    if external:
        async with db.session() as session:
            await session.execute(text(
                "UPDATE task_revisions SET external_side_effect=true WHERE id=:id"
            ), {"id": view.revision_id})
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
        ), {"id": lease.attempt_id})
    await Scheduler(db, "recovery").recover_expired(datetime.now(UTC))

    async with db.session() as session:
        action = f"task.{target}"
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action=:action"
        ), {"action": action})).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic=:action"
        ), {"action": action})).scalar_one() == 1
        assert await verify_chain(session) is True


async def test_caller_session_rolls_back_business_audit_and_outbox(db, run_id):
    from agent_control.tasks import TaskService

    service = TaskService(db)
    with pytest.raises(RuntimeError, match="rollback caller"):
        async with db.session() as session:
            view = await service.upsert_revision(
                repository_id=1,
                issue_number=106,
                task_type="develop",
                run_id=run_id,
                input_payload={"body": "audit"},
                created_by="owner",
                session=session,
            )
            await service.mark_ready(view.task_id, session=session)
            raise RuntimeError("rollback caller")
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM audit_events"))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox"
        ))).scalar_one() == 0


async def test_audit_failure_rolls_back_the_business_transition(db, run_id, monkeypatch):
    from agent_control.audit import AuditService
    from agent_control.tasks import TaskService

    view = await _ready_task(db, run_id, 107)
    original = AuditService.append

    async def fail_ready(self, session, **kwargs):
        if kwargs["action"] == "task.ready":
            raise RuntimeError("audit unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "append", fail_ready)
    service = TaskService(db)
    changed = await service.upsert_revision(
        repository_id=1,
        issue_number=107,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "changed"},
        created_by="owner",
    )
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await service.mark_ready(changed.task_id)

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_revision_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "pending"
        assert task["current_revision_id"] == changed.revision_id
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='task.ready'"
        ),)).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='task.ready'"
        ),)).scalar_one() == 1


async def test_outbox_failure_rolls_back_claim_attempt_and_audit(db, run_id, monkeypatch):
    from agent_control.audit import AuditService
    from agent_control.claims import ClaimService

    view = await _ready_task(db, run_id, 108)
    original = AuditService.emit

    async def fail_claim(self, session, **kwargs):
        if kwargs["topic"] == "task.claimed":
            raise RuntimeError("outbox unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "emit", fail_claim)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        await ClaimService(db).claim("worker", {"develop"})

    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "ready"
        assert (await session.execute(text("SELECT count(*) FROM task_attempts"))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='task.claimed'"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic='task.claimed'"
        ))).scalar_one() == 0


@pytest.mark.parametrize("update_sql", [
    "actor='tampered'",
    "action='tampered'",
    "resource_type='tampered'",
    "resource_id='tampered'",
    "run_id='tampered'",
    "task_id='tampered'",
    "request_id='tampered'",
    "result='tampered'",
    "reason='tampered'",
    "before_hash='tampered'",
    "after_hash='tampered'",
    "payload_json=jsonb_build_object('tampered',true)",
    "previous_hash='tampered'",
    "chain_hash='tampered'",
])
async def test_every_chain_material_field_detects_tampering(db, update_sql):
    service = AuditService()
    async with db.session() as session:
        await service.append(
            session,
            actor="owner",
            action="task.ready",
            resource_type="task",
            resource_id="1",
            request_id="req-1",
            result="allowed",
            run_id="run-1",
            task_id="1",
            reason="test",
            before={"status": "pending"},
            after={"status": "ready"},
            payload={"value": 1},
        )
        await service.append(
            session,
            actor="owner",
            action="task.claimed",
            resource_type="task",
            resource_id="1",
            request_id="req-2",
            result="allowed",
        )
        assert await verify_chain(session) is True
    async with db.session() as session:
        await session.execute(text(
            f"UPDATE audit_events SET {update_sql} WHERE sequence=(SELECT min(sequence) FROM audit_events)"
        ))
        assert await verify_chain(session) is False


async def test_application_role_cannot_update_or_delete_audit_rows(db):
    from uuid import uuid4

    role = "audit_test_" + uuid4().hex
    async with db.session() as session:
        await session.execute(text("RESET ROLE"))
        await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
        await session.execute(text(f'GRANT agent_control_app TO "{role}"'))
    try:
        async with db.session() as session:
            await session.execute(text(f'SET LOCAL ROLE "{role}"'))
            await AuditService().append(
                session,
                actor="application",
                action="task.ready",
                resource_type="task",
                resource_id="1",
                request_id="application-insert",
                result="allowed",
            )
        for statement in (
            "UPDATE audit_events SET reason='forbidden'",
            "DELETE FROM audit_events",
        ):
            with pytest.raises(Exception, match="permission denied"):
                async with db.session() as session:
                    await session.execute(text(f'SET LOCAL ROLE "{role}"'))
                    await session.execute(text(statement))
    finally:
        async with db.session() as session:
            await session.execute(text("RESET ROLE"))
            await session.execute(text(f'DROP ROLE IF EXISTS "{role}"'))


async def test_outbox_delivery_status_does_not_undo_committed_task(db, run_id):
    from agent_control.claims import ClaimService

    view = await _ready_task(db, run_id, 109)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    await ClaimService(db).complete(lease, {"summary": "done"})
    async with db.session() as session:
        await session.execute(text(
            "UPDATE notification_outbox SET status='dead',attempts=attempts+1 "
            "WHERE topic='task.succeeded'"
        ))
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "succeeded"


async def test_verify_script_returns_two_when_control_plane_is_disabled(monkeypatch):
    from scripts.verify_agent_control import main

    monkeypatch.delenv("AGENT_CONTROL_ENABLED", raising=False)
    monkeypatch.delenv("AGENT_CONTROL_DATABASE_URL", raising=False)
    assert await main() == 2


async def test_verify_script_reports_valid_and_tampered_chains(db, monkeypatch):
    import os

    from scripts.verify_agent_control import main

    monkeypatch.setenv("AGENT_CONTROL_ENABLED", "true")
    monkeypatch.setenv(
        "AGENT_CONTROL_DATABASE_URL", os.environ["AGENT_CONTROL_TEST_DATABASE_URL"]
    )
    assert await main() == 0
    async with db.session() as session:
        await AuditService().append(
            session,
            actor="owner",
            action="task.ready",
            resource_type="task",
            resource_id="1",
            request_id="verify-script",
            result="allowed",
        )
    async with db.session() as session:
        await session.execute(text("UPDATE audit_events SET reason='tampered'"))
    assert await main() == 3


async def test_complete_audit_and_outbox_exclude_sensitive_result_and_artifacts(
    db, run_id,
):
    from agent_control.claims import ClaimService

    secret = "CANARY_SECRET_sk_live_9f27c4e8_PRIVATE"
    model_output = "CANARY_MODEL_OUTPUT_UNRESTRICTED_GENERATED_TEXT_7319"
    sensitive_path = (
        r"C:\Users\Alice\AppData\Roaming\PrivateVendor\secrets\private-token.json"
    )
    source = "CANARY_SOURCE_PRIVATE_REPOSITORY_CREDENTIALS"
    result = {
        "summary": model_output,
        "nested": {"token": secret, "path": sensitive_path},
    }
    artifacts = (
        {
            "type": "patch",
            "path": sensitive_path,
            "sha256": "a" * 64,
            "source": source,
        },
        {
            "type": "log",
            "path": model_output,
            "sha256": "b" * 64,
            "source": secret,
        },
    )
    await _ready_task(db, run_id, 110)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    assert await ClaimService(db).complete(lease, result, artifacts) is True

    async with db.session() as session:
        audit = (await session.execute(text("""
            SELECT reason,payload_json,CAST(payload_json AS text) payload_text
            FROM audit_events WHERE action='task.succeeded'
        """))).mappings().one()
        outbox = (await session.execute(text("""
            SELECT payload_json,CAST(payload_json AS text) payload_text
            FROM notification_outbox WHERE topic='task.succeeded'
        """))).mappings().one()
        stored_result = (await session.execute(text(
            "SELECT result_json FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one()
        stored_artifacts = (await session.execute(text(
            "SELECT artifact_type,path,sha256,source FROM artifacts "
            "WHERE attempt_id=:id ORDER BY artifact_type"
        ), {"id": lease.attempt_id})).mappings().all()

    notification_text = audit["reason"] + audit["payload_text"] + outbox["payload_text"]
    for canary in (secret, model_output, sensitive_path, source):
        assert canary not in notification_text
    expected_keys = {
        "task_id", "request_id", "status", "attempt_id", "fencing_token",
        "result_recorded", "artifact_count", "artifact_sha256",
    }
    assert set(audit["payload_json"]) == expected_keys
    assert set(outbox["payload_json"]) == expected_keys
    assert audit["payload_json"]["result_recorded"] is True
    assert audit["payload_json"]["artifact_count"] == 2
    assert audit["payload_json"]["artifact_sha256"] == ["a" * 64, "b" * 64]

    assert stored_result == result
    assert [
        (row["artifact_type"], row["path"], row["sha256"], row["source"])
        for row in stored_artifacts
    ] == sorted(
        (item["type"], item["path"], item["sha256"], item["source"])
        for item in artifacts
    )


async def test_fail_audit_and_outbox_exclude_raw_error_but_preserve_business_error(
    db, run_id,
):
    from agent_control.claims import ClaimService

    secret = "CANARY_FAIL_SECRET_TOKEN_5c19e78a_PRIVATE"
    model_output = "CANARY_FAIL_MODEL_BODY_WITH_SENSITIVE_CONTEXT_8420"
    sensitive_path = r"C:\Users\Bob\.config\private-service\credentials.json"
    error = f"{secret}\n{model_output}\n{sensitive_path}\n" + "x" * 2500
    await _ready_task(db, run_id, 111)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    assert await ClaimService(db).fail(lease, error, False) is True

    async with db.session() as session:
        audit = (await session.execute(text("""
            SELECT reason,payload_json,CAST(payload_json AS text) payload_text
            FROM audit_events WHERE action='task.failed'
        """))).mappings().one()
        outbox = (await session.execute(text("""
            SELECT payload_json,CAST(payload_json AS text) payload_text
            FROM notification_outbox WHERE topic='task.failed'
        """))).mappings().one()
        stored_error = (await session.execute(text(
            "SELECT error_text FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one()

    notification_text = audit["reason"] + audit["payload_text"] + outbox["payload_text"]
    for canary in (secret, model_output, sensitive_path):
        assert canary not in notification_text
    expected_keys = {
        "task_id", "request_id", "status", "attempt_id", "fencing_token",
        "error_recorded", "retryable",
    }
    assert audit["reason"] == "task_failed_terminal"
    assert set(audit["payload_json"]) == expected_keys
    assert set(outbox["payload_json"]) == expected_keys
    assert audit["payload_json"]["error_recorded"] is True
    assert audit["payload_json"]["retryable"] is False

    assert stored_error == error[:2000]
    assert len(stored_error) == 2000
    for canary in (secret, model_output, sensitive_path):
        assert canary in stored_error
