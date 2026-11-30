import asyncio
import json
from datetime import datetime, timedelta, timezone, UTC

import pytest
from sqlalchemy import text

from agent_control.claims import ClaimService
from agent_control.scheduler import Scheduler
from agent_control.tasks import TaskService


pytestmark = pytest.mark.postgres
NOW = datetime(2026, 11, 28, 9, 0, tzinfo=UTC)


def _template(run_id, issue=30, task_type="review"):
    return {
        "repository_id": 1,
        "issue_number": issue,
        "task_type": task_type,
        "run_id": run_id,
        "input_payload": {},
    }


async def _schedule(db, run_id, *, key="morning", at=NOW, cron="0 9 * * *",
                    timezone_name="Asia/Shanghai", policy="catch_up_once", issue=30,
                    template_run_id=None):
    async with db.session() as session:
        return (await session.execute(text("""
            INSERT INTO schedules(schedule_key,task_template,cron,timezone,enabled,next_fire_at,misfire_policy)
            VALUES(:key,CAST(:template AS jsonb),:cron,:timezone,true,:at,:policy)
            RETURNING id
        """), {
            "key": key,
            "template": json.dumps(_template(template_run_id or run_id, issue)),
            "cron": cron,
            "timezone": timezone_name,
            "at": at,
            "policy": policy,
        })).scalar_one()


async def _ready_task(db, run_id, issue):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1, issue_number=issue, task_type="develop", run_id=run_id,
        input_payload={"body": "recovery"}, created_by="test",
    )
    await service.mark_ready(view.task_id)
    return view


async def _expired_task(db, run_id, issue, *, retry_count=0, external=False):
    view = await _ready_task(db, run_id, issue)
    if external:
        async with db.session() as session:
            await session.execute(text(
                "UPDATE task_revisions SET external_side_effect=true WHERE id=:id"
            ), {"id": view.revision_id})
    lease = await ClaimService(db).claim("dead", {"develop"})
    assert lease is not None and lease.task_id == view.task_id
    async with db.session() as session:
        await session.execute(text(
            "UPDATE tasks SET retry_count=:count WHERE id=:id"
        ), {"count": retry_count, "id": view.task_id})
        await session.execute(text(
            "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
        ), {"id": lease.attempt_id})
    return view, lease


async def _observe_lock_wait(db, contender):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    while loop.time() < deadline:
        if contender.done():
            return "completed"
        async with db.session() as session:
            waits = (await session.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                "AND pid<>pg_backend_pid() AND wait_event_type='Lock'"
            ))).scalar_one()
        if waits:
            return "blocked"
        await asyncio.sleep(0.01)
    return "timeout"


async def test_next_fire_uses_the_schedules_named_timezone():
    next_fire = Scheduler.next_fire("0 9 * * *", "Asia/Shanghai", NOW)
    assert next_fire == datetime(2026, 11, 29, 1, 0, tzinfo=UTC)


async def test_schedule_window_is_idempotent_and_old_leader_loses(db, run_id):
    await _schedule(db, run_id)
    old = Scheduler(db, "old")
    new = Scheduler(db, "new")
    assert await old.acquire_leadership(NOW) is not None
    assert await new.acquire_leadership(NOW + timedelta(seconds=1)) is None

    first = await old.run_once(NOW + timedelta(seconds=1))
    replay = await old.run_once(NOW + timedelta(seconds=2))
    assert (first.created, first.skipped) == (1, 0)
    assert (replay.created, replay.skipped) == (0, 0)

    async with db.session() as session:
        await session.execute(text("UPDATE scheduler_leases SET expires_at=:at"), {"at": NOW})
    new_fence = await new.acquire_leadership(NOW + timedelta(seconds=3))
    assert new_fence is not None and new_fence > old.fencing

    await _schedule(db, run_id, key="after-takeover", issue=31)
    old_report = await old.run_once(NOW + timedelta(seconds=4))
    assert (old_report.created, old_report.skipped) == (0, 0)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM schedule_runs WHERE schedule_id=(SELECT id FROM schedules WHERE schedule_key='after-takeover')"
        ))).scalar_one() == 0

    new_report = await new.run_once(NOW + timedelta(seconds=4))
    assert (new_report.created, new_report.skipped) == (1, 0)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 2


async def test_takeover_waits_for_locked_run_and_old_leader_cannot_write_after(db, run_id):
    await _schedule(db, run_id)
    locked = asyncio.Event()
    release = asyncio.Event()

    class PausingScheduler(Scheduler):
        async def _lock_leadership(self, session, now):
            owned = await super()._lock_leadership(session, now)
            if owned:
                locked.set()
                await release.wait()
            return owned

    old = PausingScheduler(db, "old")
    new = Scheduler(db, "new")
    assert await old.acquire_leadership(NOW) is not None
    old_run = asyncio.create_task(old.run_once(NOW + timedelta(seconds=29)))
    await asyncio.wait_for(locked.wait(), timeout=2)

    # This acquisition uses its own connection/transaction and must wait for old's lease row lock.
    takeover = asyncio.create_task(new.acquire_leadership(NOW + timedelta(seconds=31)))
    lock_state = await _observe_lock_wait(db, takeover)
    release.set()
    old_report, new_fence = await asyncio.wait_for(
        asyncio.gather(old_run, takeover), timeout=5
    )
    assert lock_state == "blocked"
    assert (old_report.created, old_report.skipped) == (1, 0)
    assert new_fence is not None and new_fence > old.fencing

    await _schedule(db, run_id, key="post-takeover-race", issue=32, at=NOW + timedelta(seconds=31))
    stale_report = await old.run_once(NOW + timedelta(seconds=32))
    assert (stale_report.created, stale_report.skipped) == (0, 0)
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT count(*) FROM schedule_runs WHERE schedule_id=(SELECT id FROM schedules WHERE schedule_key='post-takeover-race')"
        ))).scalar_one() == 0
    current_report = await new.run_once(NOW + timedelta(seconds=32))
    assert (current_report.created, current_report.skipped) == (1, 0)


async def test_same_window_replay_uses_unique_key_without_creating_a_second_task(db, run_id):
    schedule_id = await _schedule(db, run_id)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)
    assert (await scheduler.run_once(NOW)).created == 1

    # Force the original window to be considered again, exercising schedule_runs' unique key.
    async with db.session() as session:
        await session.execute(text(
            "UPDATE schedules SET next_fire_at=:at WHERE id=:id"
        ), {"at": NOW, "id": schedule_id})
    replay = await scheduler.run_once(NOW + timedelta(seconds=1))
    assert (replay.created, replay.skipped) == (0, 1)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM schedule_runs"))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": schedule_id})).scalar_one() > NOW


async def test_concurrent_run_once_creates_only_one_task_for_a_window(db, run_id):
    await _schedule(db, run_id)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)
    reports = await asyncio.gather(scheduler.run_once(NOW), scheduler.run_once(NOW))
    assert sum(report.created for report in reports) == 1
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM schedule_runs"))).scalar_one() == 1


async def test_process_restart_reacquires_a_new_fence_and_preserves_schedule_state(db, run_id):
    await _schedule(db, run_id)
    original = Scheduler(db, "owner")
    original_fence = await original.acquire_leadership(NOW)
    restarted = Scheduler(db, "owner")
    restarted_fence = await restarted.acquire_leadership(NOW + timedelta(seconds=1))
    assert restarted_fence is not None and restarted_fence > original_fence

    assert (await original.run_once(NOW + timedelta(seconds=2))).created == 0
    assert (await restarted.run_once(NOW + timedelta(seconds=2))).created == 1
    async with db.session() as session:
        next_fire = (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE schedule_key='morning'"
        ))).scalar_one()
    assert next_fire == datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    assert await restarted.acquire_leadership(next_fire) is not None
    assert (await restarted.run_once(next_fire)).created == 1
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM schedule_runs"))).scalar_one() == 2
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 2


@pytest.mark.parametrize("terminal_status", ["succeeded", "failed"])
async def test_terminal_task_new_window_creates_occurrence_revision_and_replays_safely(
    db, run_id, terminal_status,
):
    schedule_id = await _schedule(db, run_id)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)
    assert (await scheduler.run_once(NOW)).created == 1
    lease = await ClaimService(db).claim("worker", {"review"})
    assert lease is not None
    if terminal_status == "succeeded":
        assert await ClaimService(db).complete(lease, {"done": True}) is True
    else:
        assert await ClaimService(db).fail(lease, "terminal", False) is True

    async with db.session() as session:
        next_fire = (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": schedule_id})).scalar_one()
    assert await scheduler.acquire_leadership(next_fire) is not None
    second = await scheduler.run_once(next_fire)
    assert (second.created, second.skipped) == (1, 0)

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT id,status,current_revision_id FROM tasks"
        ))).mappings().one()
        revisions = (await session.execute(text(
            "SELECT id,input_json FROM task_revisions WHERE task_id=:id ORDER BY revision"
        ), {"id": task["id"]})).mappings().all()
        assert task["status"] == "ready"
        assert len(revisions) == 2 and task["current_revision_id"] == revisions[-1]["id"]
        assert revisions[-1]["input_json"]["_agent_schedule"] == {
            "schedule_key": "morning", "scheduled_for": next_fire.isoformat(),
        }
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(DISTINCT task_id) FROM schedule_runs"
        ))).scalar_one() == 1

        # Replaying the second occurrence must stop at schedule_runs, before revision creation.
        await session.execute(text(
            "UPDATE schedules SET next_fire_at=:at WHERE id=:id"
        ), {"at": next_fire, "id": schedule_id})
    replay = await scheduler.run_once(next_fire + timedelta(seconds=1))
    assert (replay.created, replay.skipped) == (0, 1)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 2
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1


@pytest.mark.parametrize("active_status", ["leased", "running"])
async def test_active_task_new_window_is_skipped_without_preempting_old_lease(
    db, run_id, active_status,
):
    schedule_id = await _schedule(db, run_id)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)
    assert (await scheduler.run_once(NOW)).created == 1
    lease = await ClaimService(db).claim("worker", {"review"})
    assert lease is not None
    if active_status == "running":
        assert await ClaimService(db).heartbeat(lease) is True

    async with db.session() as session:
        before = (await session.execute(text(
            "SELECT current_revision_id,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": lease.task_id})).mappings().one()
        next_fire = (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": schedule_id})).scalar_one()
    assert await scheduler.acquire_leadership(next_fire) is not None
    report = await scheduler.run_once(next_fire)
    assert (report.created, report.skipped) == (0, 1)

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_revision_id,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": lease.task_id})).mappings().one()
        assert task["status"] == active_status
        assert task["current_revision_id"] == before["current_revision_id"]
        assert task["current_attempt_id"] == before["current_attempt_id"]
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 1
        occurrence = (await session.execute(text(
            "SELECT result,task_id FROM schedule_runs WHERE schedule_id=:id AND scheduled_for=:at"
        ), {"id": schedule_id, "at": next_fire})).mappings().one()
        assert occurrence["result"] == "skipped_active"
        assert occurrence["task_id"] == lease.task_id
        assert (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": schedule_id})).scalar_one() > next_fire

    # The scheduler did not invalidate the old attempt or revision.
    assert await ClaimService(db).complete(lease, {"summary": "old lease still valid"}) is True
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1


async def test_misfire_catch_up_once_and_skip_policies(db, run_id):
    stale = NOW - timedelta(hours=3)
    catch_id = await _schedule(
        db, run_id, key="catch", at=stale, cron="0 * * * *", timezone_name="UTC", issue=40,
    )
    skip_id = await _schedule(
        db, run_id, key="skip", at=stale, cron="0 * * * *", timezone_name="UTC",
        policy="skip", issue=41,
    )
    current_id = await _schedule(
        db, run_id, key="current-skip", at=NOW, cron="0 * * * *", timezone_name="UTC",
        policy="skip", issue=42,
    )
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)

    report = await scheduler.run_once(NOW + timedelta(seconds=30))
    assert (report.created, report.skipped) == (2, 1)
    async with db.session() as session:
        runs = (await session.execute(text(
            "SELECT schedule_id,scheduled_for,result,task_id FROM schedule_runs"
        ))).mappings().all()
        by_schedule = {row["schedule_id"]: row for row in runs}
        assert by_schedule[catch_id]["scheduled_for"] == stale
        assert by_schedule[catch_id]["result"] == "claimed"
        assert by_schedule[catch_id]["task_id"] is not None
        assert by_schedule[skip_id]["result"] == "skipped"
        assert by_schedule[skip_id]["task_id"] is None
        assert by_schedule[current_id]["result"] == "claimed"
        assert by_schedule[current_id]["task_id"] is not None
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 2
        next_fires = (await session.execute(text(
            "SELECT id,next_fire_at FROM schedules"
        ))).mappings().all()
        assert all(row["next_fire_at"] == NOW + timedelta(hours=1) for row in next_fires)


async def test_task_service_caller_session_has_no_nested_commit(db, run_id):
    service = TaskService(db)
    with pytest.raises(RuntimeError, match="rollback caller"):
        async with db.session() as session:
            view = await service.upsert_revision(
                repository_id=1, issue_number=50, task_type="develop", run_id=run_id,
                input_payload={"atomic": True}, created_by="test", session=session,
            )
            await service.mark_ready(view.task_id, session=session)
            assert (await session.execute(text(
                "SELECT status FROM tasks WHERE id=:id"
            ), {"id": view.task_id})).scalar_one() == "ready"
            raise RuntimeError("rollback caller")
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 0


async def test_invalid_template_rolls_back_its_window_but_other_window_commits(db, run_id):
    invalid_id = await _schedule(
        db, run_id, key="invalid", at=NOW - timedelta(seconds=1), issue=61,
        template_run_id="missing-run",
    )
    valid_id = await _schedule(db, run_id, key="valid", at=NOW, issue=60)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)

    report = await scheduler.run_once(NOW)
    assert (report.created, report.skipped) == (1, 1)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1
        assert (await session.execute(text("SELECT count(*) FROM task_revisions"))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT issue_number FROM tasks"
        ))).scalar_one() == 60
        runs = (await session.execute(text(
            "SELECT schedule_id,result,task_id FROM schedule_runs"
        ))).mappings().all()
        by_schedule = {row["schedule_id"]: row for row in runs}
        assert by_schedule[invalid_id]["result"] == "failed"
        assert by_schedule[invalid_id]["task_id"] is None
        assert by_schedule[valid_id]["result"] == "claimed"
        assert by_schedule[valid_id]["task_id"] is not None
        assert (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": invalid_id})).scalar_one() > NOW
        assert (await session.execute(text(
            "SELECT next_fire_at FROM schedules WHERE id=:id"
        ), {"id": valid_id})).scalar_one() > NOW

    # Neither failed partial work nor a permanent batch-blocking window remains.
    assert (await scheduler.run_once(NOW + timedelta(seconds=1))).created == 0
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM schedule_runs"))).scalar_one() == 2


@pytest.mark.parametrize("cron,timezone_name", [
    ("not a cron", "UTC"),
    ("0 9 * * *", "Not/A_Real_Timezone"),
])
async def test_invalid_cron_or_timezone_is_failed_and_disabled_without_blocking_others(
    db, run_id, cron, timezone_name,
):
    invalid_id = await _schedule(
        db, run_id, key="invalid-calendar", at=NOW - timedelta(seconds=1), issue=63,
        cron=cron, timezone_name=timezone_name,
    )
    valid_id = await _schedule(db, run_id, key="valid-calendar", at=NOW, issue=64)
    scheduler = Scheduler(db, "owner")
    await scheduler.acquire_leadership(NOW)

    report = await scheduler.run_once(NOW)
    assert (report.created, report.skipped) == (1, 1)
    async with db.session() as session:
        invalid = (await session.execute(text(
            "SELECT enabled,next_fire_at FROM schedules WHERE id=:id"
        ), {"id": invalid_id})).mappings().one()
        assert invalid["enabled"] is False
        assert invalid["next_fire_at"] == NOW - timedelta(seconds=1)
        assert (await session.execute(text(
            "SELECT result FROM schedule_runs WHERE schedule_id=:id"
        ), {"id": invalid_id})).scalar_one() == "failed"
        assert (await session.execute(text(
            "SELECT result FROM schedule_runs WHERE schedule_id=:id"
        ), {"id": valid_id})).scalar_one() == "claimed"
        assert (await session.execute(text("SELECT count(*) FROM tasks"))).scalar_one() == 1

    replay = await scheduler.run_once(NOW + timedelta(seconds=1))
    assert (replay.created, replay.skipped) == (0, 0)
    async with db.session() as session:
        assert (await session.execute(text("SELECT count(*) FROM schedule_runs"))).scalar_one() == 2


async def test_external_side_effect_recovers_to_reconciling_not_retry(db, run_id):
    view, lease = await _expired_task(db, run_id, 70, external=True)
    recovered = await Scheduler(db, "recovery").recover_expired(NOW)
    assert (recovered.reconciling, recovered.retry_wait, recovered.failed) == (1, 0, 0)
    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "reconciling" and task["current_attempt_id"] is None
        assert (await session.execute(text(
            "SELECT status FROM task_attempts WHERE id=:id"
        ), {"id": lease.attempt_id})).scalar_one() == "reconciling"


async def test_recovery_uses_database_time_and_persists_bounded_jitter(db, run_id, monkeypatch):
    import agent_control.scheduler as scheduler_module

    view, lease = await _expired_task(db, run_id, 71, retry_count=3)

    class FixedRandom:
        def uniform(self, low, high):
            assert (low, high) == (0, 0.2)
            return high

    monkeypatch.setattr(scheduler_module.random, "SystemRandom", lambda: FixedRandom())
    ancient_now = datetime(2000, 1, 1, tzinfo=UTC)
    recovered = await Scheduler(db, "recovery").recover_expired(ancient_now)
    assert (recovered.retry_wait, recovered.reconciling, recovered.failed) == (1, 0, 0)
    async with db.session() as session:
        row = (await session.execute(text("""
            SELECT t.status,t.retry_count,t.current_attempt_id,t.next_run_at,a.status attempt_status,a.finished_at
            FROM tasks t JOIN task_attempts a ON a.id=:attempt WHERE t.id=:task
        """), {"task": view.task_id, "attempt": lease.attempt_id})).mappings().one()
        assert row["status"] == row["attempt_status"] == "retry_wait"
        assert row["retry_count"] == 4 and row["current_attempt_id"] is None
        assert row["next_run_at"] - row["finished_at"] == timedelta(seconds=9.6)


async def test_recovery_changes_to_failed_on_the_fifth_expired_attempt(db, run_id):
    view = await _ready_task(db, run_id, 72)
    for expected_count in range(1, 6):
        lease = await ClaimService(db).claim("dead", {"develop"})
        assert lease is not None and lease.task_id == view.task_id
        async with db.session() as session:
            await session.execute(text(
                "UPDATE task_attempts SET lease_expires_at=now()-interval '1 second' WHERE id=:id"
            ), {"id": lease.attempt_id})
        recovered = await Scheduler(db, "recovery").recover_expired(NOW)
        if expected_count < 5:
            assert (recovered.retry_wait, recovered.failed) == (1, 0)
            await TaskService(db).mark_ready(view.task_id)
        else:
            assert (recovered.retry_wait, recovered.failed) == (0, 1)

    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,retry_count,current_attempt_id FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "failed"
        assert task["retry_count"] == 5 and task["current_attempt_id"] is None
        statuses = (await session.execute(text(
            "SELECT status FROM task_attempts WHERE task_id=:id ORDER BY attempt_number"
        ), {"id": view.task_id})).scalars().all()
        assert statuses == ["retry_wait"] * 4 + ["failed"]
    assert await ClaimService(db).claim("new", {"develop"}) is None


async def test_external_side_effect_reconciles_even_at_retry_limit(db, run_id):
    view, _ = await _expired_task(db, run_id, 73, retry_count=4, external=True)
    async with db.session() as session:
        before = (await session.execute(text(
            "SELECT next_run_at FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).scalar_one()
    recovered = await Scheduler(db, "recovery").recover_expired(NOW)
    assert (recovered.retry_wait, recovered.reconciling, recovered.failed) == (0, 1, 0)
    async with db.session() as session:
        task = (await session.execute(text(
            "SELECT status,retry_count,next_run_at FROM tasks WHERE id=:id"
        ), {"id": view.task_id})).mappings().one()
        assert task["status"] == "reconciling" and task["retry_count"] == 5
        assert task["next_run_at"] == before
