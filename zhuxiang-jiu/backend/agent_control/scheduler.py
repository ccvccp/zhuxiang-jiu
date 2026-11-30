import random
from dataclasses import dataclass
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import text

from .audit import lock_audit_chain, record_task_change
from .quota import QuotaService
from .tasks import TaskService


@dataclass(frozen=True)
class SchedulerReport:
    created: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class RecoveryReport:
    retry_wait: int = 0
    reconciling: int = 0
    failed: int = 0


# Task 3 exposed this name; keep it as an alias while extending the report.
RecoveryResult = RecoveryReport


class Scheduler:
    def __init__(self, db, owner_id):
        self.db = db
        self.owner_id = owner_id
        self.fencing = None

    async def acquire_leadership(self, now):
        async with self.db.session() as session:
            fence = (await session.execute(text(
                "SELECT nextval('agent_fencing_seq') AS value"
            ))).scalar_one()
            result = await session.execute(text("""
                INSERT INTO scheduler_leases(lease_name,owner_id,fencing_token,expires_at)
                VALUES('primary',:owner,:fence,CAST(:now AS timestamptz)+interval '30 seconds')
                ON CONFLICT(lease_name) DO UPDATE SET
                  owner_id=:owner,fencing_token=:fence,expires_at=CAST(:now AS timestamptz)+interval '30 seconds'
                WHERE scheduler_leases.expires_at<:now OR scheduler_leases.owner_id=:owner
                RETURNING fencing_token
            """), {"owner": self.owner_id, "fence": fence, "now": now})
            self.fencing = result.scalar_one_or_none()
            return self.fencing

    @staticmethod
    def next_fire(cron, timezone_name, now):
        localized = now.astimezone(ZoneInfo(timezone_name))
        return croniter(cron, localized).get_next(datetime).astimezone(UTC)

    async def _lock_leadership(self, session, now):
        return (await session.execute(text(
            "SELECT 1 FROM scheduler_leases WHERE lease_name='primary' AND owner_id=:owner "
            "AND fencing_token=:fence AND expires_at>=:now FOR UPDATE"
        ), {"owner": self.owner_id, "fence": self.fencing, "now": now})).scalar_one_or_none()

    @staticmethod
    async def _advance_schedule(session, schedule, next_fire):
        await session.execute(text(
            "UPDATE schedules SET next_fire_at=:next,version=version+1 WHERE id=:id"
        ), {"next": next_fire, "id": schedule["id"]})

    async def _run_schedule(self, session, schedule, now):
        window = schedule["next_fire_at"]
        following = self.next_fire(schedule["cron"], schedule["timezone"], window)
        next_fire = self.next_fire(schedule["cron"], schedule["timezone"], now)
        skip_misfire = schedule["misfire_policy"] == "skip" and following <= now
        inserted = await session.execute(text(
            "INSERT INTO schedule_runs(schedule_id,scheduled_for,actual_at,result) "
            "VALUES(:id,:window,:now,:result) ON CONFLICT DO NOTHING RETURNING id"
        ), {
            "id": schedule["id"], "window": window, "now": now,
            "result": "skipped" if skip_misfire else "claimed",
        })
        if inserted.first() is None:
            await self._advance_schedule(session, schedule, next_fire)
            return False
        if skip_misfire:
            await self._advance_schedule(session, schedule, next_fire)
            return False

        template = dict(schedule["task_template"])
        identity = {
            "repo": template["repository_id"],
            "issue": template["issue_number"],
            "kind": template["task_type"],
        }
        existing = (await session.execute(text(
            "SELECT id,status FROM tasks WHERE repository_id=:repo "
            "AND issue_number=:issue AND task_type=:kind FOR UPDATE"
        ), identity)).mappings().first()
        if existing is not None and existing["status"] in {"leased", "running"}:
            await session.execute(text(
                "UPDATE schedule_runs SET result='skipped_active',task_id=:task "
                "WHERE schedule_id=:id AND scheduled_for=:window"
            ), {"task": existing["id"], "id": schedule["id"], "window": window})
            await self._advance_schedule(session, schedule, next_fire)
            return False

        input_payload = dict(template["input_payload"])
        input_payload["_agent_schedule"] = {
            "schedule_key": schedule["schedule_key"],
            "scheduled_for": window.isoformat(),
        }
        tasks = TaskService(self.db)
        view = await tasks.upsert_revision(
            repository_id=template["repository_id"],
            issue_number=template["issue_number"],
            task_type=template["task_type"],
            run_id=template["run_id"],
            input_payload=input_payload,
            created_by="scheduler:" + self.owner_id,
            session=session,
        )
        if not view.created:
            await session.execute(text(
                "UPDATE schedule_runs SET result='skipped_existing',task_id=:task "
                "WHERE schedule_id=:id AND scheduled_for=:window"
            ), {"task": view.task_id, "id": schedule["id"], "window": window})
            await self._advance_schedule(session, schedule, next_fire)
            return False
        await tasks.mark_ready(view.task_id, session=session)
        await session.execute(text(
            "UPDATE schedule_runs SET task_id=:task "
            "WHERE schedule_id=:id AND scheduled_for=:window"
        ), {"task": view.task_id, "id": schedule["id"], "window": window})
        await self._advance_schedule(session, schedule, next_fire)
        return True

    async def _record_schedule_failure(self, session, schedule, now):
        try:
            next_fire = self.next_fire(schedule["cron"], schedule["timezone"], now)
        except Exception:
            next_fire = None
        await session.execute(text(
            "INSERT INTO schedule_runs(schedule_id,scheduled_for,actual_at,result) "
            "VALUES(:id,:window,:now,'failed') "
            "ON CONFLICT(schedule_id,scheduled_for) DO UPDATE SET "
            "actual_at=:now,result='failed',task_id=NULL"
        ), {"id": schedule["id"], "window": schedule["next_fire_at"], "now": now})
        if next_fire is None:
            await session.execute(text(
                "UPDATE schedules SET enabled=false,version=version+1 WHERE id=:id"
            ), {"id": schedule["id"]})
        else:
            await self._advance_schedule(session, schedule, next_fire)

    async def run_once(self, now):
        created = skipped = 0
        async with self.db.session() as session:
            await lock_audit_chain(session)
            # Serialize takeover with an active run: this row lock is held to transaction end.
            if not await self._lock_leadership(session, now):
                return SchedulerReport()
            due = (await session.execute(text(
                "SELECT * FROM schedules WHERE enabled=true AND next_fire_at<=:now "
                "ORDER BY next_fire_at FOR UPDATE SKIP LOCKED"
            ), {"now": now})).mappings().all()
            for schedule in due:
                try:
                    async with session.begin_nested():
                        was_created = await self._run_schedule(session, schedule, now)
                except Exception:
                    # The occurrence savepoint rolled back all partial task/window writes.
                    skipped += 1
                    await self._record_schedule_failure(session, schedule, now)
                else:
                    if was_created:
                        created += 1
                    else:
                        skipped += 1
        return SchedulerReport(created, skipped)

    async def recover_expired(self, now):
        """Recover attempts expired according to the database's transaction time."""
        retry_wait = reconciling = failed = 0
        async with self.db.session() as session:
            await lock_audit_chain(session)
            # Direct administrative recovery may run without a scheduler lease. Once
            # leadership has been acquired, however, every recovery batch must prove
            # that this exact fence is still current before changing task ownership.
            if self.fencing is not None and not await self._lock_leadership(session, now):
                return RecoveryReport()
            candidates = (await session.execute(text(
                "SELECT DISTINCT task_id FROM task_attempts "
                "WHERE status IN ('leased','running') AND lease_expires_at<=now() ORDER BY task_id"
            ))).scalars().all()
            for task_id in candidates:
                task = (await session.execute(text(
                    "SELECT * FROM tasks WHERE id=:task FOR UPDATE SKIP LOCKED"
                ), {"task": task_id})).mappings().first()
                if task is None:
                    continue
                rows = (await session.execute(text(
                    "SELECT a.id attempt_id,a.revision_id,r.external_side_effect "
                    "FROM task_attempts a JOIN task_revisions r ON r.id=a.revision_id "
                    "WHERE a.task_id=:task AND a.status IN ('leased','running') "
                    "AND a.lease_expires_at<=now() ORDER BY a.leased_at FOR UPDATE OF a SKIP LOCKED"
                ), {"task": task_id})).mappings().all()
                for row in rows:
                    target = ("reconciling" if row["external_side_effect"] else
                              "failed" if task["retry_count"] >= 4 else "retry_wait")
                    delay = None
                    if target == "retry_wait":
                        base_delay = min(300, 2 ** task["retry_count"])
                        delay = base_delay * (1 + random.SystemRandom().uniform(0, 0.2))
                    await session.execute(text(
                        "UPDATE task_attempts SET status=:target,finished_at=now() WHERE id=:attempt"
                    ), {"target": target, "attempt": row["attempt_id"]})
                    await QuotaService(self.db).release_attempt_in_session(
                        session, task_id, row["attempt_id"],
                    )
                    after = task
                    if (task["current_attempt_id"] == row["attempt_id"]
                            and task["current_revision_id"] == row["revision_id"]):
                        updated = await session.execute(text(
                            "UPDATE tasks SET status=:target,current_attempt_id=NULL,"
                            "retry_count=retry_count+1,next_run_at=CASE WHEN :target='retry_wait' "
                            "THEN now()+make_interval(secs=>:delay) ELSE next_run_at END,"
                            "state_version=state_version+1,updated_at=now() "
                            "WHERE id=:task AND current_attempt_id=:attempt AND current_revision_id=:revision "
                            "RETURNING *"
                        ), {"target": target, "delay": delay, "task": task_id,
                            "attempt": row["attempt_id"], "revision": row["revision_id"]})
                        if updated.rowcount != 1:
                            raise RuntimeError("expired task ownership changed during recovery")
                        after = updated.mappings().one()
                    await record_task_change(
                        session,
                        actor="scheduler:" + self.owner_id,
                        action=f"task.{target}",
                        task_id=task_id,
                        run_id=task["run_id"],
                        before=task,
                        after=after,
                        reason="lease expired",
                        payload={
                            "attempt_id": str(row["attempt_id"]),
                            "revision_id": str(row["revision_id"]),
                            "external_side_effect": row["external_side_effect"],
                        },
                    )
                    if target == "reconciling":
                        reconciling += 1
                    elif target == "failed":
                        failed += 1
                    else:
                        retry_wait += 1
        return RecoveryReport(retry_wait=retry_wait, reconciling=reconciling, failed=failed)
