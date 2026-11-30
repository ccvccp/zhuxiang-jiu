import hashlib
import json
import secrets
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text

from .audit import lock_audit_chain, record_task_change
from .quota import QuotaService


class StaleLease(RuntimeError):
    pass


@dataclass(frozen=True)
class Lease:
    attempt_id: UUID
    task_id: UUID
    revision_id: UUID
    revision: int
    fencing_token: int
    lease_token: str
    input_payload: dict


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class ClaimService:
    def __init__(self, db):
        self.db = db

    async def claim(self, worker_id, capabilities, lease_seconds=60, quota_hook=None):
        if not worker_id or not capabilities or lease_seconds < 15:
            raise ValueError("worker, capabilities and a lease of at least 15 seconds are required")
        token = secrets.token_urlsafe(32)
        async with self.db.session() as session:
            await lock_audit_chain(session)
            row = (await session.execute(text("""
                SELECT t.id task_id,t.run_id,t.repository_id,t.status,t.state_version,t.current_revision_id,
                  t.current_revision_id revision_id,t.current_attempt_id,r.revision,r.input_json
                FROM tasks t JOIN runs run ON run.run_id=t.run_id
                JOIN task_revisions r ON r.id=t.current_revision_id
                WHERE t.status IN ('ready','retry_wait') AND t.next_run_at<=now()
                  AND t.task_type=ANY(:capabilities) AND run.paused=false
                  AND NOT EXISTS(
                    SELECT 1 FROM emergency_stops s
                    WHERE s.enabled=true AND (
                      s.scope_type='global'
                      OR (s.scope_type='repository' AND s.scope_key=CAST(t.repository_id AS text))
                    ))
                  AND NOT EXISTS(
                    SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id=d.prerequisite_task_id
                    WHERE d.task_id=t.id AND p.status<>d.required_status)
                ORDER BY t.priority,t.created_at FOR UPDATE OF t SKIP LOCKED LIMIT 1
            """), {"capabilities": list(capabilities)})).mappings().first()
            if row is None:
                return None
            reservation_ids = []
            if quota_hook is not None:
                reservation_ids = await quota_hook.before_attempt(session, row) or []
            attempt = (await session.execute(text("""
                INSERT INTO task_attempts(task_id,revision_id,attempt_number,worker_id,lease_token_hash,
                  status,leased_at,lease_expires_at,heartbeat_at)
                SELECT :task,:revision,coalesce(max(attempt_number),0)+1,:worker,:hash,'leased',now(),
                  now()+make_interval(secs=>:seconds),now() FROM task_attempts WHERE task_id=:task
                RETURNING id,fencing_token
            """), {"task": row["task_id"], "revision": row["revision_id"], "worker": worker_id,
                   "hash": token_hash(token), "seconds": lease_seconds})).mappings().one()
            bound = 0
            for reservation_id in reservation_ids:
                result = await session.execute(text("""
                    UPDATE quota_reservations SET attempt_id=:attempt
                    WHERE id=:id AND task_id=:task AND attempt_id IS NULL AND status='reserved'
                """), {"attempt": attempt["id"], "id": reservation_id,
                       "task": row["task_id"]})
                if result.rowcount != 1:
                    raise ValueError("quota reservation binding failed")
                bound += 1
            if bound != len(reservation_ids):
                raise ValueError("quota reservation binding count mismatch")
            after = (await session.execute(text(
                "UPDATE tasks SET status='leased',current_attempt_id=:attempt,state_version=state_version+1 "
                "WHERE id=:task RETURNING *"
            ), {"attempt": attempt["id"], "task": row["task_id"]})).mappings().one()
            await record_task_change(
                session,
                actor=worker_id,
                action="task.claimed",
                task_id=row["task_id"],
                run_id=row["run_id"],
                before=row,
                after=after,
                payload={
                    "attempt_id": str(attempt["id"]),
                    "revision_id": str(row["revision_id"]),
                    "fencing_token": attempt["fencing_token"],
                },
            )
            return Lease(attempt["id"], row["task_id"], row["revision_id"], row["revision"],
                         attempt["fencing_token"], token, row["input_json"])

    async def _own(self, session, lease):
        task = (await session.execute(text(
            "SELECT * FROM tasks WHERE id=:task FOR UPDATE"
        ), {"task": lease.task_id})).mappings().first()
        row = (await session.execute(text(
            "SELECT a.*,r.revision revision_number,(a.lease_expires_at>now()) lease_valid "
            "FROM task_attempts a JOIN task_revisions r ON r.id=a.revision_id "
            "WHERE a.id=:id AND a.task_id=:task FOR UPDATE OF a"
        ), {"id": lease.attempt_id, "task": lease.task_id})).mappings().first()
        valid = (task is not None and row is not None
                 and task["status"] in {"leased", "running"}
                 and task["current_attempt_id"] == lease.attempt_id
                 and task["current_revision_id"] == lease.revision_id
                 and row["lease_token_hash"] == token_hash(lease.lease_token)
                 and row["fencing_token"] == lease.fencing_token
                 and row["revision_id"] == lease.revision_id
                 and row["revision_number"] == lease.revision
                 and row["status"] in {"leased", "running"} and row["lease_valid"])
        if not valid:
            raise StaleLease("attempt, revision, fencing token or lease is stale")
        return task, row

    async def heartbeat(self, lease):
        async with self.db.session() as session:
            await lock_audit_chain(session)
            before, attempt = await self._own(session, lease)
            await session.execute(text(
                "UPDATE task_attempts SET status='running',heartbeat_at=now(),"
                "lease_expires_at=GREATEST(lease_expires_at,now()+(lease_expires_at-heartbeat_at)) "
                "WHERE id=:id"
            ), {"id": lease.attempt_id})
            updated = await session.execute(text(
                "UPDATE tasks SET status='running' WHERE id=:id "
                "AND current_attempt_id=:attempt AND current_revision_id=:revision RETURNING *"
            ), {"id": lease.task_id, "attempt": lease.attempt_id, "revision": lease.revision_id})
            if updated.rowcount != 1:
                raise StaleLease("task current attempt or revision changed")
            after = updated.mappings().one()
            await record_task_change(
                session,
                actor=attempt["worker_id"],
                action="task.running",
                task_id=lease.task_id,
                run_id=before["run_id"],
                before=before,
                after=after,
                payload={
                    "attempt_id": str(lease.attempt_id),
                    "fencing_token": lease.fencing_token,
                },
            )
            return True

    async def complete(self, lease, result, artifacts=(), usage=None):
        artifact_list = list(artifacts)
        artifact_sha256 = []
        for item in artifact_list:
            value = item["sha256"]
            if not (isinstance(value, str) and len(value) == 64
                    and all(char in "0123456789abcdefABCDEF" for char in value)):
                raise ValueError("artifact SHA-256 must be exactly 64 hexadecimal characters")
            artifact_sha256.append(value.lower())
        async with self.db.session() as session:
            await lock_audit_chain(session)
            before, attempt = await self._own(session, lease)
            await QuotaService(self.db).settle_in_session(session, lease, usage)
            await session.execute(text(
                "UPDATE task_attempts SET status='succeeded',result_json=CAST(:result AS jsonb),finished_at=now() WHERE id=:id"
            ), {"id": lease.attempt_id, "result": json.dumps(result, sort_keys=True)})
            updated = await session.execute(text(
                "UPDATE tasks SET status='succeeded',current_attempt_id=NULL,state_version=state_version+1 "
                "WHERE id=:id AND current_attempt_id=:attempt AND current_revision_id=:revision RETURNING *"
            ), {"id": lease.task_id, "attempt": lease.attempt_id, "revision": lease.revision_id})
            if updated.rowcount != 1:
                raise StaleLease("task current attempt or revision changed")
            after = updated.mappings().one()
            for item, normalized_sha in zip(artifact_list, artifact_sha256, strict=True):
                await session.execute(text(
                    "INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source) "
                    "SELECT run_id,:attempt,:kind,:path,:sha,:source FROM tasks WHERE id=:task"
                ), {"attempt": lease.attempt_id, "kind": item["type"], "path": item["path"],
                    "sha": normalized_sha, "source": item["source"], "task": lease.task_id})
            await record_task_change(
                session,
                actor=attempt["worker_id"],
                action="task.succeeded",
                task_id=lease.task_id,
                run_id=before["run_id"],
                before=before,
                after=after,
                payload={
                    "attempt_id": str(lease.attempt_id),
                    "fencing_token": lease.fencing_token,
                    "result_recorded": result is not None,
                    "artifact_count": len(artifact_list),
                    "artifact_sha256": artifact_sha256,
                },
            )
            return True

    async def fail(self, lease, error, retryable, usage=None):
        bounded_error = error[:2000]
        async with self.db.session() as session:
            await lock_audit_chain(session)
            before, attempt = await self._own(session, lease)
            await QuotaService(self.db).settle_in_session(session, lease, usage)
            target = "retry_wait" if retryable else "failed"
            await session.execute(text(
                "UPDATE task_attempts SET status=:target,error_text=:error,finished_at=now() WHERE id=:id"
            ), {"target": target, "error": bounded_error, "id": lease.attempt_id})
            updated = await session.execute(text(
                "UPDATE tasks SET status=:target,current_attempt_id=NULL,retry_count=retry_count+1,"
                "next_run_at=CASE WHEN :retryable THEN now()+make_interval(secs=>least(300,power(2,retry_count+1))) ELSE next_run_at END "
                "WHERE id=:id AND current_attempt_id=:attempt AND current_revision_id=:revision RETURNING *"
            ), {"target": target, "retryable": retryable, "id": lease.task_id,
                "attempt": lease.attempt_id, "revision": lease.revision_id})
            if updated.rowcount != 1:
                raise StaleLease("task current attempt or revision changed")
            after = updated.mappings().one()
            await record_task_change(
                session,
                actor=attempt["worker_id"],
                action=f"task.{target}",
                task_id=lease.task_id,
                run_id=before["run_id"],
                before=before,
                after=after,
                reason="task_failed_retryable" if retryable else "task_failed_terminal",
                payload={
                    "attempt_id": str(lease.attempt_id),
                    "fencing_token": lease.fencing_token,
                    "error_recorded": bool(bounded_error),
                    "retryable": retryable,
                },
            )
            return True
