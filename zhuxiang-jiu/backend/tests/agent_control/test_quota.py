import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import text

from agent_control.claims import ClaimService
from agent_control.quota import QuotaExceeded, QuotaService, Usage
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres


@pytest.fixture(autouse=True)
async def quota_state(db):
    async with db.session() as session:
        await session.execute(text("TRUNCATE quota_reservations, quota_accounts"))
    yield
    async with db.session() as session:
        await session.execute(text("TRUNCATE quota_reservations, quota_accounts"))


async def _ready_task(db, run_id, issue, repository_id=1):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=repository_id,
        issue_number=issue,
        task_type="develop",
        run_id=run_id,
        input_payload={"body": "quota test"},
        created_by="quota-test",
    )
    await service.mark_ready(view.task_id)
    return view


async def _account(db, scope_type, scope_key, **limits):
    columns = {
        "max_concurrency": None,
        "max_model_calls": None,
        "max_tokens": None,
        "max_runtime_seconds": None,
        "max_github_calls": None,
        **limits,
    }
    async with db.session() as session:
        return (await session.execute(text("""
            INSERT INTO quota_accounts(
              scope_type,scope_key,max_concurrency,max_model_calls,max_tokens,
              max_runtime_seconds,max_github_calls
            ) VALUES(
              :scope_type,:scope_key,:max_concurrency,:max_model_calls,:max_tokens,
              :max_runtime_seconds,:max_github_calls
            ) RETURNING id
        """), {
            "scope_type": scope_type,
            "scope_key": str(scope_key),
            **columns,
        })).scalar_one()


def _usage(model_calls=1, input_tokens=4, output_tokens=3, github_calls=1,
           runtime_seconds=5):
    return Usage(
        model_calls=model_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        github_calls=github_calls,
        runtime_seconds=runtime_seconds,
    )


def _small_quota(db):
    return QuotaService(
        db,
        reserve_model_calls=1,
        reserve_tokens=10,
        reserve_runtime=20,
        reserve_github=1,
    )


@pytest.mark.parametrize("field", [
    "model_calls", "input_tokens", "output_tokens", "github_calls", "runtime_seconds",
])
@pytest.mark.parametrize("value", [-1, True, False, 1.5, "1", None])
async def test_usage_rejects_negative_non_integer_and_bool_values(field, value):
    values = {
        "model_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "github_calls": 0,
        "runtime_seconds": 0,
    }
    values[field] = value
    with pytest.raises(ValueError, match="non-negative integers"):
        Usage(**values)


async def test_usage_accepts_zero_and_sums_input_and_output_tokens(db, run_id):
    await _ready_task(db, run_id, 100)
    await _account(db, "run", run_id)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    await ClaimService(db).complete(lease, {"ok": True}, usage=_usage(
        model_calls=0, input_tokens=2, output_tokens=3, github_calls=0,
        runtime_seconds=0,
    ))
    usage = await quota.run_usage(run_id)
    assert usage["tokens"] == 5
    assert usage["reserved_tokens"] == 0


async def test_concurrent_claims_cannot_overbook_run_budget(db, run_id):
    await _ready_task(db, run_id, 101)
    await _account(db, "run", run_id, max_concurrency=1)
    quota = _small_quota(db)
    results = await asyncio.gather(*[
        ClaimService(db).claim(f"worker-{n}", {"develop"}, quota_hook=quota)
        for n in range(8)
    ], return_exceptions=True)
    leases = [item for item in results if item is not None and not isinstance(item, Exception)]
    assert len(leases) == 1
    assert all(item is None or item in leases or isinstance(item, QuotaExceeded)
               for item in results)


async def test_account_row_lock_prevents_overbooking_across_ready_tasks(db, run_id):
    for issue in range(110, 114):
        await _ready_task(db, run_id, issue)
    await _account(db, "run", run_id, max_concurrency=2)
    quota = _small_quota(db)
    results = await asyncio.gather(*[
        ClaimService(db).claim(f"worker-{n}", {"develop"}, quota_hook=quota)
        for n in range(8)
    ], return_exceptions=True)
    leases = [item for item in results if item is not None and not isinstance(item, Exception)]
    assert len(leases) == 2
    assert all(item is None or item in leases or isinstance(item, QuotaExceeded)
               for item in results)
    assert (await quota.run_usage(run_id))["concurrency"] == 2


@pytest.mark.parametrize("limit", [
    {"max_model_calls": 0},
    {"max_tokens": 9},
    {"max_runtime_seconds": 19},
    {"max_github_calls": 0},
])
async def test_every_usage_dimension_blocks_an_over_budget_claim(db, run_id, limit):
    view = await _ready_task(db, run_id, 120)
    await _account(db, "run", run_id, **limit)
    with pytest.raises(QuotaExceeded):
        await ClaimService(db).claim("worker", {"develop"}, quota_hook=_small_quota(db))
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "ready"
        assert (await session.execute(text(
            "SELECT count(*) FROM task_attempts"
        ))).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM quota_reservations"
        ))).scalar_one() == 0


async def test_null_limits_are_unlimited_and_settled_actual_usage_counts(db, run_id):
    await _ready_task(db, run_id, 121)
    await _account(db, "run", run_id, max_model_calls=2)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    await ClaimService(db).complete(lease, {"ok": True}, usage=_usage(model_calls=2))
    await _ready_task(db, run_id, 122)
    with pytest.raises(QuotaExceeded, match="model"):
        await ClaimService(db).claim("worker-2", {"develop"}, quota_hook=quota)


async def test_run_and_repository_reservations_settle_to_actual_usage(db, run_id):
    await _ready_task(db, run_id, 123)
    run_account = await _account(db, "run", run_id)
    repository_account = await _account(db, "repository", 1)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    async with db.session() as session:
        reserved = (await session.execute(text("""
            SELECT account_id,attempt_id,model_calls,tokens,runtime_seconds,github_calls
            FROM quota_reservations ORDER BY account_id
        """))).mappings().all()
    assert {row["account_id"] for row in reserved} == {run_account, repository_account}
    assert all(row["attempt_id"] == lease.attempt_id for row in reserved)
    assert all(row["model_calls"] == 1 and row["tokens"] == 10 for row in reserved)

    actual = _usage(model_calls=2, input_tokens=4, output_tokens=3,
                    github_calls=1, runtime_seconds=5)
    await ClaimService(db).complete(lease, {"ok": True}, usage=actual)
    async with db.session() as session:
        settled = (await session.execute(text("""
            SELECT account_id,status,model_calls,tokens,runtime_seconds,github_calls,
                   actual_json,settled_at
            FROM quota_reservations ORDER BY account_id
        """))).mappings().all()
    assert len(settled) == 2
    for row in settled:
        assert row["status"] == "settled"
        assert (row["model_calls"], row["tokens"], row["runtime_seconds"],
                row["github_calls"]) == (2, 7, 5, 1)
        assert row["actual_json"] == {
            "model_calls": 2, "tokens": 7, "runtime_seconds": 5, "github_calls": 1,
        }
        assert row["settled_at"] is not None
    usage = await quota.run_usage(run_id)
    assert usage == {
        "model_calls": 4,
        "tokens": 14,
        "runtime_seconds": 10,
        "github_calls": 2,
        "reserved_model_calls": 0,
        "reserved_tokens": 0,
        "reserved_runtime_seconds": 0,
        "reserved_github_calls": 0,
        "concurrency": 0,
    }


async def test_retries_share_the_run_budget_across_attempts(db, run_id):
    view = await _ready_task(db, run_id, 124)
    await _account(db, "run", run_id, max_model_calls=2)
    quota = _small_quota(db)
    claims = ClaimService(db)
    first = await claims.claim("worker-1", {"develop"}, quota_hook=quota)
    assert first is not None
    await claims.fail(first, "retry", True, usage=_usage(model_calls=1))
    await TaskService(db).mark_ready(view.task_id)
    second = await claims.claim("worker-2", {"develop"}, quota_hook=quota)
    assert second is not None and second.attempt_id != first.attempt_id
    await claims.fail(second, "terminal", False, usage=_usage(model_calls=1))
    assert (await quota.run_usage(run_id))["model_calls"] == 2

    await _ready_task(db, run_id, 125)
    with pytest.raises(QuotaExceeded, match="model"):
        await claims.claim("worker-3", {"develop"}, quota_hook=quota)


@pytest.mark.parametrize("terminal", ["complete", "fail"])
async def test_reserved_quota_requires_usage_and_failed_settlement_rolls_back(
    db, run_id, terminal,
):
    view = await _ready_task(db, run_id, 126)
    await _account(db, "run", run_id)
    lease = await ClaimService(db).claim(
        "worker", {"develop"}, quota_hook=_small_quota(db),
    )
    assert lease is not None
    claims = ClaimService(db)
    with pytest.raises(ValueError, match="usage"):
        if terminal == "complete":
            await claims.complete(lease, {"ok": True})
        else:
            await claims.fail(lease, "failed", False)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT count(*) FROM quota_reservations WHERE status='reserved'"
        ))).scalar_one() == 1


async def test_claim_rolls_back_when_any_reservation_binding_fails(db, run_id):
    view = await _ready_task(db, run_id, 127)
    await _account(db, "run", run_id)
    quota = _small_quota(db)
    original = quota.before_attempt

    async def invalid_binding(session, task_row):
        reservation_ids = await original(session, task_row)
        return [*reservation_ids, uuid4()]

    quota.before_attempt = invalid_binding
    with pytest.raises(ValueError, match="binding"):
        await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "ready"
        assert (await session.execute(text("SELECT count(*) FROM task_attempts"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM quota_reservations"))).scalar_one() == 0


async def test_public_settle_rejects_duplicate_and_partial_settlement(db, run_id):
    await _ready_task(db, run_id, 128)
    await _account(db, "run", run_id)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    await quota.settle(lease, _usage(model_calls=2))
    with pytest.raises(ValueError, match="settlement"):
        await quota.settle(lease, _usage(model_calls=2))
    assert (await quota.run_usage(run_id))["model_calls"] == 2


async def test_partial_multi_account_settlement_is_an_error_and_rolls_back(db, run_id):
    view = await _ready_task(db, run_id, 129)
    await _account(db, "run", run_id)
    await _account(db, "repository", 1)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    async with db.session() as session:
        reservation_id = (await session.execute(text(
            "SELECT id FROM quota_reservations ORDER BY created_at,id LIMIT 1"
        ))).scalar_one()
        await session.execute(text(
            "UPDATE quota_reservations SET status='settled',settled_at=now() WHERE id=:id"
        ), {"id": reservation_id})
    with pytest.raises(ValueError, match="settlement"):
        await ClaimService(db).complete(lease, {"ok": True}, usage=_usage())
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT count(*) FROM quota_reservations WHERE status='reserved'"
        ))).scalar_one() == 1


async def test_release_expired_returns_count_and_frees_only_expired_reservations(db, run_id):
    first_view = await _ready_task(db, run_id, 130)
    second_view = await _ready_task(db, run_id, 131)
    await _account(db, "run", run_id, max_concurrency=2)
    quota = _small_quota(db)
    first = await ClaimService(db).claim("worker-1", {"develop"}, quota_hook=quota)
    second = await ClaimService(db).claim("worker-2", {"develop"}, quota_hook=quota)
    assert first is not None and second is not None
    assert {first.task_id, second.task_id} == {first_view.task_id, second_view.task_id}
    async with db.session() as session:
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
        ), {"id": first.attempt_id})
    assert await quota.release_expired() == 1
    assert await quota.release_expired() == 0
    usage = await quota.run_usage(run_id)
    assert usage["concurrency"] == 1
    assert usage["reserved_model_calls"] == 1
    async with db.session() as session:
        statuses = (await session.execute(text(
            "SELECT attempt_id,status FROM quota_reservations"
        ))).mappings().all()
    assert {(row["attempt_id"], row["status"]) for row in statuses} == {
        (first.attempt_id, "released"), (second.attempt_id, "reserved"),
    }


@pytest.mark.parametrize("terminal", ["complete", "fail"])
async def test_terminal_quota_task_attempt_audit_and_outbox_roll_back_together(
    db, run_id, terminal, monkeypatch,
):
    from agent_control.audit import AuditService

    view = await _ready_task(db, run_id, 132)
    await _account(db, "run", run_id)
    lease = await ClaimService(db).claim(
        "worker", {"develop"}, quota_hook=_small_quota(db),
    )
    assert lease is not None
    original = AuditService.emit

    async def fail_outbox(self, session, **kwargs):
        if kwargs["topic"] in {"task.succeeded", "task.failed"}:
            raise RuntimeError("outbox unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "emit", fail_outbox)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        if terminal == "complete":
            await ClaimService(db).complete(lease, {"ok": True}, usage=_usage())
        else:
            await ClaimService(db).fail(lease, "failed", False, usage=_usage())
    action = "task.succeeded" if terminal == "complete" else "task.failed"
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT status FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "leased"
        assert (await session.execute(text(
            "SELECT status,actual_json FROM quota_reservations"
        ))).mappings().one() == {"status": "reserved", "actual_json": {}}
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action=:action"
        ), {"action": action})).scalar_one() == 0
        assert (await session.execute(text(
            "SELECT count(*) FROM notification_outbox WHERE topic=:action"
        ), {"action": action})).scalar_one() == 0


async def test_quota_terminal_audit_and_outbox_do_not_leak_model_content(db, run_id):
    secret = "model-body-that-must-not-be-copied"
    await _ready_task(db, run_id, 133)
    await _account(db, "run", run_id)
    lease = await ClaimService(db).claim(
        "worker", {"develop"}, quota_hook=_small_quota(db),
    )
    assert lease is not None
    await ClaimService(db).complete(
        lease, {"model_output": secret}, usage=_usage(),
    )
    async with db.session() as session:
        rows = (await session.execute(text("""
            SELECT CAST(payload_json AS text) payload_text
            FROM audit_events WHERE action='task.succeeded'
            UNION ALL
            SELECT CAST(payload_json AS text) payload_text
            FROM notification_outbox WHERE topic='task.succeeded'
        """))).scalars().all()
    assert len(rows) == 2
    assert all(secret not in payload and "model_output" not in payload for payload in rows)
    assert all(str(lease.attempt_id) in payload for payload in rows)
    assert all(json.loads(payload)["status"] == "succeeded" for payload in rows)


@pytest.mark.parametrize("mutation", [
    "token", "fencing", "revision_id", "revision", "current_attempt", "expired",
])
async def test_public_settle_rejects_stale_lease_without_changing_reservation(
    db, run_id, mutation,
):
    from dataclasses import replace
    from agent_control.claims import StaleLease

    await _ready_task(db, run_id, 140)
    await _account(db, "run", run_id)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    async with db.session() as session:
        before = dict((await session.execute(text("""
            SELECT status,model_calls,tokens,runtime_seconds,github_calls,
                   actual_json,settled_at,attempt_id
            FROM quota_reservations WHERE attempt_id=:attempt
        """), {"attempt": lease.attempt_id})).mappings().one())
        if mutation == "current_attempt":
            await session.execute(text(
                "UPDATE tasks SET current_attempt_id=:replacement WHERE id=:task"
            ), {"replacement": uuid4(), "task": lease.task_id})
        elif mutation == "expired":
            await session.execute(text(
                "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' "
                "WHERE id=:attempt"
            ), {"attempt": lease.attempt_id})

    stale = {
        "token": replace(lease, lease_token=lease.lease_token + "forged"),
        "fencing": replace(lease, fencing_token=lease.fencing_token + 1),
        "revision_id": replace(lease, revision_id=uuid4()),
        "revision": replace(lease, revision=lease.revision + 1),
    }.get(mutation, lease)
    with pytest.raises(StaleLease):
        await quota.settle(stale, _usage(model_calls=9))
    async with db.session() as session:
        after = dict((await session.execute(text("""
            SELECT status,model_calls,tokens,runtime_seconds,github_calls,
                   actual_json,settled_at,attempt_id
            FROM quota_reservations WHERE attempt_id=:attempt
        """), {"attempt": lease.attempt_id})).mappings().one())
    assert after == before


@pytest.mark.parametrize("terminal", ["complete", "fail"])
async def test_complete_or_fail_after_public_settle_does_not_settle_twice(
    db, run_id, terminal,
):
    await _ready_task(db, run_id, 141)
    await _account(db, "run", run_id)
    quota = _small_quota(db)
    lease = await ClaimService(db).claim("worker", {"develop"}, quota_hook=quota)
    assert lease is not None
    await quota.settle(lease, _usage(model_calls=2, input_tokens=5, output_tokens=3))
    if terminal == "complete":
        assert await ClaimService(db).complete(lease, {"ok": True}) is True
        target = "succeeded"
    else:
        assert await ClaimService(db).fail(lease, "failed", False) is True
        target = "failed"
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT r.status,r.model_calls,r.tokens,t.status task_status
            FROM quota_reservations r JOIN tasks t ON t.id=r.task_id
            WHERE r.attempt_id=:attempt
        """), {"attempt": lease.attempt_id})).mappings().one()
    assert row == {
        "status": "settled", "model_calls": 2, "tokens": 8, "task_status": target,
    }


@pytest.mark.parametrize("order", ["settle_first", "claim_first"])
async def test_settle_and_claim_account_locks_have_deterministic_budget_order(
    db, run_id, order,
):
    old_view = await _ready_task(db, run_id, 142)
    new_view = await _ready_task(db, run_id, 143)
    max_models = 10 if order == "settle_first" else 12
    await _account(db, "run", run_id, max_model_calls=max_models)
    old_quota = QuotaService(
        db, reserve_model_calls=6, reserve_tokens=0,
        reserve_runtime=0, reserve_github=0,
    )
    old_lease = await ClaimService(db).claim(
        "old-worker", {"develop"}, quota_hook=old_quota,
    )
    assert old_lease is not None and old_lease.task_id == old_view.task_id
    locked = asyncio.Event()
    release = asyncio.Event()

    class PausingQuota(QuotaService):
        def __init__(self, *args, controlled_task_id, **kwargs):
            super().__init__(*args, **kwargs)
            self.controlled_task_id = controlled_task_id

        async def _lock_accounts(self, session, task_row):
            accounts = await super()._lock_accounts(session, task_row)
            if task_row["task_id"] == self.controlled_task_id:
                locked.set()
                await release.wait()
            return accounts

    new_quota = QuotaService(
        db, reserve_model_calls=4, reserve_tokens=0,
        reserve_runtime=0, reserve_github=0,
    )
    settle_quota = QuotaService(db)

    async def settle_with_existing_ownership():
        async with db.session() as session:
            await ClaimService(db)._own(session, old_lease)
            return await settle_quota.settle_in_session(
                session, old_lease, _usage(
                    model_calls=8, input_tokens=0, output_tokens=0,
                    github_calls=0, runtime_seconds=0,
                ),
            )

    settle_task = claim_task = None
    try:
        if order == "settle_first":
            settle_quota = PausingQuota(db, controlled_task_id=old_lease.task_id)
            settle_task = asyncio.create_task(settle_with_existing_ownership())
            await asyncio.wait_for(locked.wait(), timeout=2)
            claim_task = asyncio.create_task(ClaimService(db).claim(
                "new-worker", {"develop"}, quota_hook=new_quota,
            ))
        else:
            new_quota = PausingQuota(
                db, reserve_model_calls=4, reserve_tokens=0,
                reserve_runtime=0, reserve_github=0,
                controlled_task_id=new_view.task_id,
            )
            claim_task = asyncio.create_task(ClaimService(db).claim(
                "new-worker", {"develop"}, quota_hook=new_quota,
            ))
            await asyncio.wait_for(locked.wait(), timeout=2)
            settle_task = asyncio.create_task(settle_with_existing_ownership())

        await _wait_for_lock_wait(db, "FROM quota_accounts")
        release.set()
        settled, claimed = await asyncio.wait_for(
            asyncio.gather(settle_task, claim_task, return_exceptions=True), timeout=5,
        )
        assert settled == 1
        if order == "settle_first":
            assert isinstance(claimed, QuotaExceeded)
        else:
            assert not isinstance(claimed, Exception) and claimed is not None
        usage = await QuotaService(db).run_usage(run_id)
        assert usage["model_calls"] == 8
        assert usage["model_calls"] + usage["reserved_model_calls"] <= max_models
        if order == "claim_first":
            assert usage["reserved_model_calls"] == 4
        else:
            assert usage["reserved_model_calls"] == 0
    finally:
        release.set()
        tasks = [task for task in (settle_task, claim_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _wait_for_lock_wait(db, query_marker):
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        async with db.session() as session:
            waits = (await session.execute(text("""
                SELECT count(*) FROM pg_stat_activity
                WHERE datname=current_database() AND pid<>pg_backend_pid()
                  AND wait_event_type='Lock' AND query LIKE :marker
            """), {"marker": f"%{query_marker}%"})).scalar_one()
        if waits:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting for PostgreSQL lock: {query_marker}")
