import asyncio
import pytest
from agent_control.claims import ClaimService, StaleLease
from agent_control.tasks import TaskService
from datetime import UTC

pytestmark = pytest.mark.postgres


async def _ready_task(db, run_id, issue=20):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1, issue_number=issue, task_type="develop", run_id=run_id,
        input_payload={"body": "atomic"}, created_by="test",
    )
    await service.mark_ready(view.task_id)
    return view


async def test_only_one_of_twenty_workers_can_claim(db, run_id):
    await _ready_task(db, run_id)
    results = await asyncio.gather(*[
        ClaimService(db).claim(f"worker-{n}", {"develop"}) for n in range(20)
    ])
    leases = [item for item in results if item is not None]
    assert len(leases) == 1


async def test_old_worker_cannot_complete_after_lease_expiry(db, run_id):
    from datetime import datetime, timezone
    from agent_control.scheduler import Scheduler

    view = await _ready_task(db, run_id, 21)
    first = await ClaimService(db).claim("old", {"develop"}, lease_seconds=15)
    assert first is not None
    async with db.session() as session:
        from sqlalchemy import text
        await session.execute(text("UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"), {"id": first.attempt_id})
    recovered = await Scheduler(db, "recovery").recover_expired(datetime.now(UTC))
    assert recovered.retry_wait == 1
    await TaskService(db).mark_ready(view.task_id)
    second = await ClaimService(db).claim("new", {"develop"})
    assert second is not None and second.fencing_token > first.fencing_token
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(first, {"summary": "stale"})
    assert await ClaimService(db).complete(second, {"summary": "current"}) is True


async def test_stale_token_fencing_and_revision_are_rejected_by_every_owner_operation(db, run_id):
    from dataclasses import replace
    from uuid import uuid4

    view = await _ready_task(db, run_id, 22)
    lease = await ClaimService(db).claim("owner", {"develop"})
    assert lease is not None
    stale_leases = [
        replace(lease, lease_token=lease.lease_token + "old"),
        replace(lease, fencing_token=lease.fencing_token + 1),
        replace(lease, revision_id=uuid4()),
        replace(lease, revision=lease.revision + 1),
    ]
    for stale in stale_leases:
        with pytest.raises(StaleLease):
            await ClaimService(db).heartbeat(stale)
        with pytest.raises(StaleLease):
            await ClaimService(db).complete(stale, {"summary": "stale"})
        with pytest.raises(StaleLease):
            await ClaimService(db).fail(stale, "stale", True)

    await TaskService(db).upsert_revision(
        repository_id=1, issue_number=22, task_type="develop", run_id=run_id,
        input_payload={"body": "changed"}, created_by="test",
    )
    with pytest.raises(StaleLease):
        await ClaimService(db).heartbeat(lease)
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(lease, {"summary": "stale"})
    with pytest.raises(StaleLease):
        await ClaimService(db).fail(lease, "stale", True)
    assert view.revision_id == lease.revision_id


async def test_expired_lease_cannot_heartbeat_complete_or_fail_without_recovery(db, run_id):
    from sqlalchemy import text

    await _ready_task(db, run_id, 23)
    lease = await ClaimService(db).claim("expired", {"develop"})
    assert lease is not None
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
        ), {"id": lease.attempt_id})

    with pytest.raises(StaleLease):
        await ClaimService(db).heartbeat(lease)
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(lease, {"summary": "expired"})
    with pytest.raises(StaleLease):
        await ClaimService(db).fail(lease, "expired", True)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": lease.task_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "leased"


async def test_quota_hook_failure_rolls_back_reservation_and_attempt(db, run_id):
    from sqlalchemy import text

    view = await _ready_task(db, run_id, 24)

    class RejectingQuota:
        async def before_attempt(self, session, task_row):
            assert task_row["task_id"] == view.task_id
            await session.execute(text(
                "INSERT INTO scheduler_leases(lease_name,owner_id,fencing_token,expires_at) "
                "VALUES('quota-test','quota',1,now()+interval '1 minute')"
            ))
            raise RuntimeError("quota exhausted")

    with pytest.raises(RuntimeError, match="quota exhausted"):
        await ClaimService(db).claim("worker", {"develop"}, quota_hook=RejectingQuota())
    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "ready"
        assert task["current_attempt_id"] is None
        assert (await session.execute(text("SELECT count(*) FROM task_attempts"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM scheduler_leases"))).scalar_one() == 0


async def test_recovery_separates_retry_and_external_reconciliation(db, run_id):
    from datetime import datetime, timezone
    from sqlalchemy import text
    from agent_control.scheduler import Scheduler

    normal = await _ready_task(db, run_id, 25)
    external = await _ready_task(db, run_id, 26)
    live = await _ready_task(db, run_id, 27)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_revisions SET external_side_effect=true WHERE id=:id"
        ), {"id": external.revision_id})
    leases = {}
    for _ in range(3):
        lease = await ClaimService(db).claim("worker", {"develop"})
        assert lease is not None
        leases[lease.task_id] = lease
    async with db.session() as session:
        for task_id in (normal.task_id, external.task_id):
            await session.execute(text(
                "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
            ), {"id": leases[task_id].attempt_id})

    recovered = await Scheduler(db, "recovery").recover_expired(datetime.now(UTC))
    assert (recovered.retry_wait, recovered.reconciling) == (1, 1)
    async with db.session() as session:
        rows = (await session.execute(text(
            "SELECT t.id,t.status,current_attempt_id,a.status attempt_status "
            "FROM tasks t JOIN task_attempts a ON a.task_id=t.id"
        ))).mappings().all()
        by_task = {row["id"]: row for row in rows}
        assert by_task[normal.task_id]["status"] == "retry_wait"
        assert by_task[normal.task_id]["attempt_status"] == "retry_wait"
        assert by_task[normal.task_id]["current_attempt_id"] is None
        assert by_task[external.task_id]["status"] == "reconciling"
        assert by_task[external.task_id]["attempt_status"] == "reconciling"
        assert by_task[external.task_id]["current_attempt_id"] is None
        assert by_task[live.task_id]["status"] == "leased"
        assert by_task[live.task_id]["attempt_status"] == "leased"
        assert by_task[live.task_id]["current_attempt_id"] == leases[live.task_id].attempt_id
    again = await Scheduler(db, "recovery").recover_expired(datetime.now(UTC))
    assert (again.retry_wait, again.reconciling) == (0, 0)


async def test_heartbeat_completion_artifacts_and_hashed_token(db, run_id):
    from agent_control.claims import token_hash
    from sqlalchemy import text

    await _ready_task(db, run_id, 28)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    async with db.session() as session:
        stored = (await session.execute(text(
            "SELECT lease_token_hash FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one()
        assert stored == token_hash(lease.lease_token)
        assert stored != lease.lease_token
    assert await ClaimService(db).heartbeat(lease) is True
    assert await ClaimService(db).complete(lease, {"summary": "done"}, artifacts=({
        "type": "patch", "path": "output.patch", "sha256": "a" * 64, "source": "test",
    },)) is True
    async with db.session() as session:
        attempt = (await session.execute(text(
            "SELECT status,result_json FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).mappings().one()
        assert attempt["status"] == "succeeded"
        assert attempt["result_json"] == {"summary": "done"}
        assert (await session.execute(text(
            "SELECT count(*) FROM artifacts WHERE attempt_id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == 1


@pytest.mark.parametrize("retryable,target", [(True, "retry_wait"), (False, "failed")])
async def test_fail_records_bounded_error_and_releases_task(db, run_id, retryable, target):
    from sqlalchemy import text

    view = await _ready_task(db, run_id, 29 if retryable else 30)
    lease = await ClaimService(db).claim("worker", {"develop"})
    assert lease is not None
    assert await ClaimService(db).fail(lease, "x" * 2500, retryable) is True
    async with db.session() as session:
        attempt = (await session.execute(text(
            "SELECT status,error_text FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).mappings().one()
        task = (await session.execute(text(
            "SELECT status,current_attempt_id,retry_count FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert attempt["status"] == target
        assert len(attempt["error_text"]) == 2000
        assert task["status"] == target
        assert task["current_attempt_id"] is None
        assert task["retry_count"] == 1


def _named_test_database(db, application_name):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    named = object.__new__(type(db))
    named._engine = create_async_engine(
        db._engine.url,
        pool_pre_ping=True,
        connect_args={"server_settings": {"application_name": application_name}},
    )
    named._sessions = async_sessionmaker(named._engine, expire_on_commit=False)
    return named


async def test_complete_task_lock_orders_revision_upsert_after_old_completion(db, run_id):
    from sqlalchemy import text

    view = await _ready_task(db, run_id, 31)
    lease = await ClaimService(db).claim("old-worker", {"develop"})
    assert lease is not None
    owned = asyncio.Event()
    release_complete = asyncio.Event()

    class PausingClaimService(ClaimService):
        async def _own(self, session, owned_lease):
            row = await super()._own(session, owned_lease)
            owned.set()
            await release_complete.wait()
            return row

    complete_task = asyncio.create_task(
        PausingClaimService(db).complete(lease, {"summary": "old complete"})
    )
    await asyncio.wait_for(owned.wait(), timeout=2)

    async def unrelated_advisory_writer():
        async with db.session() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(741852963)"))

    # This writer uses the same advisory key and query shape, but must never be
    # mistaken for the upsert connection by the observer below.
    unrelated_task = asyncio.create_task(unrelated_advisory_writer())
    upsert_db = _named_test_database(db, "test-upsert-lock-target")
    try:
        upsert_task = asyncio.create_task(TaskService(upsert_db).upsert_revision(
            repository_id=1, issue_number=31, task_type="develop", run_id=run_id,
            input_payload={"body": "new revision"}, created_by="test",
        ))
        lock_state = await _wait_for_upsert_lock_or_completion(
            db, upsert_task, application_name="test-upsert-lock-target",
        )
        release_complete.set()
        completed, changed, _unrelated = await asyncio.wait_for(
            asyncio.gather(complete_task, upsert_task, unrelated_task), timeout=5
        )
    finally:
        release_complete.set()
        await upsert_db.dispose()

    assert completed is True
    assert changed.created is True
    assert lock_state == "blocked", "upsert_revision passed the old worker's task lock"
    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_revision_id,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "pending"
        assert task["current_revision_id"] == changed.revision_id
        assert task["current_attempt_id"] is None
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "succeeded"


async def test_revision_change_retires_active_attempt_and_releases_quota(db, run_id):
    from sqlalchemy import text
    from agent_control.quota import QuotaService

    view = await _ready_task(db, run_id, 32)
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO quota_accounts(scope_type,scope_key,max_concurrency) "
            "VALUES('run',:run,1)"
        ), {"run": run_id})
    quota = QuotaService(db)
    old = await ClaimService(db).claim("old-worker", {"develop"}, quota_hook=quota)
    assert old is not None

    changed = await TaskService(db).upsert_revision(
        repository_id=1, issue_number=32, task_type="develop", run_id=run_id,
        input_payload={"body": "replacement"}, created_by="test",
    )

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_revision_id,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "pending"
        assert task["current_revision_id"] == changed.revision_id
        assert task["current_attempt_id"] is None
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": old.attempt_id})).scalar_one() == "cancelled"
        assert (await session.execute(text(
            "SELECT status FROM quota_reservations WHERE attempt_id=:id"
        ), {"id": old.attempt_id})).scalar_one() == "released"

    await TaskService(db).mark_ready(view.task_id)
    new = await ClaimService(db).claim("new-worker", {"develop"}, quota_hook=quota)
    assert new is not None and new.revision_id == changed.revision_id
    assert new.fencing_token > old.fencing_token
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(old, {"summary": "stale"})


async def test_revision_change_with_unknown_side_effect_waits_for_reconciliation(db, run_id):
    from sqlalchemy import text

    view = await _ready_task(db, run_id, 33)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_revisions SET external_side_effect=true WHERE id=:id"
        ), {"id": view.revision_id})
    old = await ClaimService(db).claim("old-worker", {"develop"})
    assert old is not None

    changed = await TaskService(db).upsert_revision(
        repository_id=1, issue_number=33, task_type="develop", run_id=run_id,
        input_payload={"body": "replacement after unknown side effect"}, created_by="test",
    )

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_revision_id,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "reconciling"
        assert task["current_revision_id"] == changed.revision_id
        assert task["current_attempt_id"] is None
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": old.attempt_id})).scalar_one() == "reconciling"

    assert await ClaimService(db).claim("new-worker", {"develop"}) is None
    with pytest.raises(ValueError, match="task cannot transition to ready"):
        await TaskService(db).mark_ready(view.task_id)
    with pytest.raises(StaleLease):
        await ClaimService(db).complete(old, {"summary": "stale"})


async def _wait_for_upsert_lock_or_completion(db, upsert_task, *, application_name):
    from sqlalchemy import text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while loop.time() < deadline:
        if upsert_task.done():
            return "completed"
        async with db.session() as session:
            lock_waits = (await session.execute(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname=current_database() AND pid<>pg_backend_pid() "
                "AND application_name=:application_name "
                "AND wait_event_type='Lock' AND wait_event='advisory' "
                "AND query LIKE '%pg_advisory_xact_lock(741852963)%'"
            ), {"application_name": application_name})).scalar_one()
        if lock_waits:
            return "blocked"
        await asyncio.sleep(0.01)
    return "timeout"


async def test_heartbeat_preserves_the_persisted_effective_lease_duration(db, run_id):
    from sqlalchemy import text

    await _ready_task(db, run_id, 32)
    lease = await ClaimService(db).claim("worker", {"develop"}, lease_seconds=60)
    assert lease is not None

    async def timing():
        async with db.session() as session:
            return (await session.execute(text(
                "SELECT heartbeat_at,lease_expires_at FROM task_attempts WHERE id=:id"
            ), {"id": lease.attempt_id})).mappings().one()

    initial = await timing()
    initial_duration = initial["lease_expires_at"] - initial["heartbeat_at"]
    assert initial_duration.total_seconds() == 60
    assert await ClaimService(db).heartbeat(lease) is True
    first = await timing()
    assert first["lease_expires_at"] >= initial["lease_expires_at"]
    assert first["lease_expires_at"] - first["heartbeat_at"] == initial_duration

    await asyncio.sleep(0.05)
    assert await ClaimService(db).heartbeat(lease) is True
    second = await timing()
    assert second["lease_expires_at"] > first["lease_expires_at"]
    assert second["lease_expires_at"] - second["heartbeat_at"] == initial_duration
