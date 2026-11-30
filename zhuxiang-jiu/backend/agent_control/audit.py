import hashlib
import json
from uuid import UUID, uuid4

from sqlalchemy import text


def canonical(value) -> str:
    return json.dumps(value or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class AuditService:
    async def append(
        self,
        session,
        *,
        actor,
        action,
        resource_type,
        resource_id,
        request_id,
        result,
        run_id="",
        task_id="",
        reason="",
        before=None,
        after=None,
        payload=None,
    ) -> UUID:
        await session.execute(text("SELECT pg_advisory_xact_lock(741852963)"))
        previous = (await session.execute(text(
            "SELECT chain_hash FROM audit_events ORDER BY sequence DESC LIMIT 1"
        ))).scalar_one_or_none() or "0" * 64
        material = {
            "actor": actor,
            "action": action,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "request_id": request_id,
            "result": result,
            "run_id": run_id,
            "task_id": task_id,
            "reason": reason,
            "before_hash": digest(before) if before is not None else "",
            "after_hash": digest(after) if after is not None else "",
            "payload": payload or {},
            "previous_hash": previous,
        }
        chain = hashlib.sha256(canonical(material).encode("utf-8")).hexdigest()
        return (await session.execute(text("""
            INSERT INTO audit_events(
              actor,action,resource_type,resource_id,run_id,task_id,request_id,
              result,reason,before_hash,after_hash,payload_json,previous_hash,chain_hash
            )
            VALUES(
              :actor,:action,:resource_type,:resource_id,:run_id,:task_id,:request_id,
              :result,:reason,:before_hash,:after_hash,CAST(:payload AS jsonb),:previous_hash,:chain_hash
            ) RETURNING event_id
        """), {
            **material,
            "payload": canonical(payload),
            "chain_hash": chain,
        })).scalar_one()

    async def emit(self, session, *, topic, aggregate_id, payload) -> UUID:
        return (await session.execute(text("""
            INSERT INTO notification_outbox(topic,aggregate_id,payload_json)
            VALUES(:topic,:aggregate,CAST(:payload AS jsonb)) RETURNING event_id
        """), {
            "topic": topic,
            "aggregate": aggregate_id,
            "payload": canonical(payload),
        })).scalar_one()


async def lock_audit_chain(session) -> None:
    """Serialize chain writers before they acquire task or attempt row locks."""
    await session.execute(text("SELECT pg_advisory_xact_lock(741852963)"))


def task_snapshot(row) -> dict:
    return {
        "status": row["status"],
        "state_version": row["state_version"],
        "current_revision_id": (
            str(row["current_revision_id"])
            if row["current_revision_id"] is not None else None
        ),
        "current_attempt_id": (
            str(row["current_attempt_id"])
            if row["current_attempt_id"] is not None else None
        ),
    }


async def record_task_change(
    session,
    *,
    actor,
    action,
    task_id,
    run_id,
    before,
    after,
    reason="",
    payload=None,
) -> UUID:
    request_id = str(uuid4())
    details = {
        "task_id": str(task_id),
        "request_id": request_id,
        "status": after["status"],
        **(payload or {}),
    }
    service = AuditService()
    event_id = await service.append(
        session,
        actor=actor,
        action=action,
        resource_type="task",
        resource_id=str(task_id),
        request_id=request_id,
        result="allowed",
        run_id=str(run_id),
        task_id=str(task_id),
        reason=reason,
        before=task_snapshot(before),
        after=task_snapshot(after),
        payload=details,
    )
    await service.emit(
        session,
        topic=action,
        aggregate_id=str(task_id),
        payload=details,
    )
    return event_id


async def verify_chain(session) -> bool:
    rows = await session.stream(text(
        "SELECT * FROM audit_events ORDER BY sequence"
    ))
    previous = "0" * 64
    async for row in rows.mappings():
        material = {
            key: row[key]
            for key in (
                "actor", "action", "resource_type", "resource_id", "request_id",
                "result", "run_id", "task_id", "reason", "before_hash",
                "after_hash", "previous_hash",
            )
        }
        material["payload"] = row["payload_json"]
        expected = hashlib.sha256(canonical(material).encode("utf-8")).hexdigest()
        if row["previous_hash"] != previous or row["chain_hash"] != expected:
            return False
        previous = row["chain_hash"]
    return True
