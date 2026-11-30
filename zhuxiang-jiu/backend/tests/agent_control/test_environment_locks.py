import asyncio
import json
import uuid
from dataclasses import fields, replace

import pytest
from sqlalchemy import text

from agent_control.emergency_stop_extensions import EmergencyStopExtensions
from agent_control.environment_locks import (
    EnvironmentLease,
    EnvironmentLockService,
    StaleEnvironmentLease,
)


pytestmark = pytest.mark.postgres
SHA = "d" * 40
SECRET = "never-copy-this-stop-secret-to-audit"


@pytest.fixture(autouse=True)
async def production_state(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE deployment_execution_requests,deployment_step_evidence,environment_locks,
                     deployment_attempts,deployment_approvals,deployment_plans,emergency_stops,
                     notification_inbox,notification_deliveries,audit_events,notification_outbox
        """))


async def create_run(db, repository_id=1):
    run_id = "test-" + uuid.uuid4().hex
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,:repository,'lock test')"
        ), {"run": run_id, "repository": repository_id})
    return run_id


async def create_attempt(db, run_id, environment="staging", status="authorized"):
    plan_hash = uuid.uuid4().hex + uuid.uuid4().hex
    async with db.session() as session:
        plan_id = (await session.execute(text("""
            INSERT INTO deployment_plans(
              run_id,environment,merge_commit,plan_hash,plan_json,expected_revision
            ) VALUES(:run,:environment,:sha,:hash,'{}',1) RETURNING id
        """), {
            "run": run_id, "environment": environment, "sha": SHA, "hash": plan_hash,
        })).scalar_one()
        approval_id = (await session.execute(text("""
            INSERT INTO deployment_approvals(
              plan_id,run_id,environment,merge_commit,plan_hash,scope,
              approved_by,request_id,expires_at
            ) VALUES(
              :plan,:run,:environment,:sha,:hash,:scope,1,:request,now()+interval '5 minutes'
            ) RETURNING id
        """), {
            "plan": plan_id, "run": run_id, "environment": environment, "sha": SHA,
            "hash": plan_hash, "scope": f"deployment:{environment}@{SHA}",
            "request": "lock-test-" + uuid.uuid4().hex,
        })).scalar_one()
        attempt_id = (await session.execute(text("""
            INSERT INTO deployment_attempts(
              approval_id,run_id,environment,merge_commit,plan_hash,fencing_token,status
            ) VALUES(
              :approval,:run,:environment,:sha,:hash,nextval('agent_fencing_seq'),:status
            ) RETURNING id
        """), {
            "approval": approval_id, "run": run_id, "environment": environment,
            "sha": SHA, "hash": plan_hash, "status": status,
        })).scalar_one()
    return attempt_id


@pytest.fixture
async def approval_attempt(db, run_id):
    return await create_attempt(db, run_id)


@pytest.fixture
async def environment_lease(db, run_id, approval_attempt):
    lease = await EnvironmentLockService(db).acquire(
        run_id, "staging", "worker-one", approval_attempt,
    )
    assert lease is not None
    return lease


async def test_only_one_of_eight_competitors_acquires_an_environment(
    db, run_id, approval_attempt,
):
    results = await asyncio.gather(*[
        EnvironmentLockService(db).acquire(
            run_id, "staging", f"worker-{number}", approval_attempt,
        ) for number in range(8)
    ])
    winners = [lease for lease in results if lease is not None]
    assert len(winners) == 1
    assert winners[0].fencing_token > 0
    async with db.session() as session:
        persisted = (await session.execute(text("""
            SELECT state,expires_at>now() AS unexpired
            FROM environment_locks WHERE environment='staging'
        """))).mappings().one()
    assert persisted == {"state": "held", "unexpired": True}


async def test_exact_reentry_returns_same_lease_without_renewing(
    db, environment_lease,
):
    async with db.session() as session:
        original_expiry = (await session.execute(text(
            "SELECT expires_at FROM environment_locks WHERE environment=:environment"
        ), {"environment": environment_lease.environment})).scalar_one()
    again = await EnvironmentLockService(db).acquire(
        environment_lease.run_id,
        environment_lease.environment,
        environment_lease.owner_id,
        environment_lease.attempt_id,
    )
    assert again == environment_lease
    async with db.session() as session:
        persisted_expiry = (await session.execute(text(
            "SELECT expires_at FROM environment_locks WHERE environment=:environment"
        ), {"environment": environment_lease.environment})).scalar_one()
    assert persisted_expiry == original_expiry


@pytest.mark.parametrize("identity", ["run", "attempt", "owner"])
async def test_active_lock_rejects_a_different_identity(
    db, environment_lease, identity,
):
    run_id = environment_lease.run_id
    attempt_id = environment_lease.attempt_id
    owner_id = environment_lease.owner_id
    if identity == "run":
        run_id = await create_run(db)
        attempt_id = await create_attempt(db, run_id)
    elif identity == "attempt":
        attempt_id = await create_attempt(db, run_id)
    else:
        owner_id = "another-worker"
    result = await EnvironmentLockService(db).acquire(
        run_id, environment_lease.environment, owner_id, attempt_id,
    )
    assert result is None
    await EnvironmentLockService(db).assert_current(environment_lease)


async def test_release_is_idempotent_and_allows_a_new_owner(db, environment_lease):
    service = EnvironmentLockService(db)
    await service.release(environment_lease)
    await service.release(environment_lease)
    assert await service.renew(environment_lease) is False
    with pytest.raises(StaleEnvironmentLease):
        await service.assert_current(environment_lease)

    new_run = await create_run(db)
    new_attempt = await create_attempt(db, new_run)
    new = await service.acquire(new_run, "staging", "worker-two", new_attempt)
    assert new is not None
    assert new.fencing_token > environment_lease.fencing_token
    await service.release(environment_lease)
    await service.assert_current(new)


async def test_expired_takeover_fences_every_old_lease_operation(db, environment_lease):
    service = EnvironmentLockService(db)
    old = environment_lease
    await service.expire_for_test(old.environment)
    assert await service.renew(old) is False
    with pytest.raises(StaleEnvironmentLease):
        await service.assert_current(old)

    new_run = await create_run(db)
    new_attempt = await create_attempt(db, new_run)
    new = await service.acquire(new_run, old.environment, "new-worker", new_attempt)
    assert new is not None
    assert new.fencing_token > old.fencing_token
    assert await service.renew(new) is True
    assert await service.renew(old) is False
    await service.release(old)
    with pytest.raises(StaleEnvironmentLease):
        await service.assert_current(old)
    await service.assert_current(new)


async def test_renew_extends_only_the_current_valid_lease(db, environment_lease):
    service = EnvironmentLockService(db)
    async with db.session() as session:
        previous_expiry = (await session.execute(text(
            "SELECT expires_at FROM environment_locks WHERE environment=:environment"
        ), {"environment": environment_lease.environment})).scalar_one()
    assert await service.renew(environment_lease) is True
    async with db.session() as session:
        current_expiry = (await session.execute(text(
            "SELECT expires_at FROM environment_locks WHERE environment=:environment"
        ), {"environment": environment_lease.environment})).scalar_one()
    assert current_expiry > previous_expiry
    await service.assert_current(environment_lease)


async def test_public_lease_fields_exactly_match_the_brief(environment_lease):
    expected = ("environment", "run_id", "attempt_id", "owner_id", "fencing_token")
    assert tuple(field.name for field in fields(EnvironmentLease)) == expected
    assert tuple(vars(environment_lease)) == expected


async def test_database_expiry_is_enforced_without_public_lease_metadata(
    db, environment_lease,
):
    service = EnvironmentLockService(db)
    await service.expire_for_test(environment_lease.environment)
    await service.release(environment_lease)
    assert await service.renew(environment_lease) is False
    with pytest.raises(StaleEnvironmentLease):
        await service.assert_current(environment_lease)
    async with db.session() as session:
        persisted = (await session.execute(text("""
            SELECT state,expires_at<=now() AS expired
            FROM environment_locks WHERE environment=:environment
        """), {"environment": environment_lease.environment})).mappings().one()
    assert persisted == {"state": "held", "expired": True}


@pytest.mark.parametrize("field,value", [
    ("environment", "production"),
    ("run_id", "tampered-run"),
    ("attempt_id", uuid.uuid4()),
    ("attempt_id", "not-a-uuid"),
    ("owner_id", "tampered-secret-owner"),
    ("fencing_token", 999999999),
    ("fencing_token", 2 ** 80),
    ("fencing_token", "not-an-integer"),
])
async def test_tampered_lease_is_uniformly_rejected_without_changing_current_lock(
    db, environment_lease, field, value,
):
    service = EnvironmentLockService(db)
    tampered = replace(environment_lease, **{field: value})
    with pytest.raises(StaleEnvironmentLease) as caught:
        await service.assert_current(tampered)
    message = str(caught.value)
    assert "tampered" not in message
    assert environment_lease.owner_id not in message
    assert environment_lease.run_id not in message
    assert environment_lease.environment not in message
    assert await service.renew(tampered) is False
    await service.release(tampered)
    await service.assert_current(environment_lease)


@pytest.mark.parametrize("scope,key,actor,reason", [
    ("unknown", "", "actor", "reason"),
    ("global", "staging", "actor", "reason"),
    ("repository", "", "actor", "reason"),
    ("repository", "not-a-number", "actor", "reason"),
    ("environment", "", "actor", "reason"),
    ("environment", "Production", "actor", "reason"),
    ("global", "", "", "reason"),
    ("global", "", "actor", " "),
])
async def test_stop_request_validates_scope_key_actor_and_reason(
    db, scope, key, actor, reason,
):
    with pytest.raises(ValueError):
        await EmergencyStopExtensions(db).request_stop(scope, key, actor, reason)


@pytest.mark.parametrize("scope,key", [
    ("global", ""),
    ("repository", "1"),
    ("environment", "staging"),
])
async def test_stop_request_updates_only_exact_in_scope_attempt_ids(
    db, run_id, scope, key,
):
    target_authorized = await create_attempt(db, run_id, "staging", "authorized")
    target_running = await create_attempt(db, run_id, "staging", "running")
    target_finished = await create_attempt(db, run_id, "staging", "succeeded")
    unrelated_run = await create_run(db, repository_id=2)
    unrelated_environment = "production" if scope == "environment" else "staging"
    unrelated = await create_attempt(
        db, unrelated_run, unrelated_environment, "running",
    )

    await EmergencyStopExtensions(db).request_stop(
        scope, key, "operator", f"cooperative stop {SECRET}",
    )

    async with db.session() as session:
        statuses = dict((await session.execute(text(
            "SELECT id,status FROM deployment_attempts"
        ))).all())
        assert statuses[target_authorized] == "awaiting_safe_stop"
        assert statuses[target_running] == "awaiting_safe_stop"
        assert statuses[target_finished] == "succeeded"
        assert statuses[unrelated] == (
            "awaiting_safe_stop" if scope == "global" else "running"
        )
        stop = (await session.execute(text(
            "SELECT scope_type,scope_key,enabled,actor FROM emergency_stops"
        ))).mappings().one()
        assert stop == {
            "scope_type": scope, "scope_key": key, "enabled": True, "actor": "operator",
        }
        audit_payloads = (await session.execute(text(
            "SELECT payload_json FROM audit_events"
        ))).scalars().all()
        outbox_payloads = (await session.execute(text(
            "SELECT payload_json FROM notification_outbox"
        ))).scalars().all()
    assert len(audit_payloads) == len(outbox_payloads) == 1
    assert SECRET not in json.dumps(audit_payloads + outbox_payloads)


@pytest.mark.parametrize("scope,key", [
    ("global", ""),
    ("repository", "1"),
    ("environment", "staging"),
])
async def test_safe_point_checks_all_stop_scopes(db, environment_lease, scope, key):
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES(:scope,:key,true,'test','operator')
        """), {"scope": scope, "key": key})
    assert await EmergencyStopExtensions(db).should_stop_at_safe_point(
        environment_lease,
    ) is True


@pytest.mark.parametrize("scope,key", [("repository", "2"), ("environment", "production")])
async def test_unrelated_repository_or_environment_stop_does_not_stop_lease(
    db, environment_lease, scope, key,
):
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO emergency_stops(scope_type,scope_key,enabled,reason,actor)
            VALUES(:scope,:key,true,'test','operator')
        """), {"scope": scope, "key": key})
    assert await EmergencyStopExtensions(db).should_stop_at_safe_point(
        environment_lease,
    ) is False


@pytest.mark.parametrize("status", ["awaiting_safe_stop", "succeeded", "failed", "blocked"])
async def test_safe_point_stops_for_non_executable_attempt_status(
    db, environment_lease, status,
):
    async with db.session() as session:
        await session.execute(text(
            "UPDATE deployment_attempts SET status=:status WHERE id=:attempt"
        ), {"status": status, "attempt": environment_lease.attempt_id})
    assert await EmergencyStopExtensions(db).should_stop_at_safe_point(
        environment_lease,
    ) is True


async def test_safe_point_rejects_stale_lease_before_accepting_stop_state(
    db, environment_lease,
):
    service = EnvironmentLockService(db)
    await service.expire_for_test(environment_lease.environment)
    with pytest.raises(StaleEnvironmentLease):
        await EmergencyStopExtensions(db).should_stop_at_safe_point(environment_lease)


async def test_safe_point_database_failure_fails_closed(db, environment_lease, monkeypatch):
    def broken_session():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db, "session", broken_session)
    assert await EmergencyStopExtensions(db).should_stop_at_safe_point(
        environment_lease,
    ) is True
