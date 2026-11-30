import hashlib
import json
from contextlib import asynccontextmanager

from sqlalchemy import text

from .audit import lock_audit_chain, record_task_change
from .contracts import RevisionView
from .quota import QuotaService


@asynccontextmanager
async def _session(db, session):
    if session is not None:
        yield session
    else:
        async with db.session() as owned:
            yield owned


def canonical_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class TaskService:
    def __init__(self, db):
        self.db = db

    async def mark_ready(self, task_id, *, session=None) -> None:
        async with _session(self.db, session) as active:
            await lock_audit_chain(active)
            before = (await active.execute(text(
                "SELECT * FROM tasks WHERE id=:id FOR UPDATE"
            ), {"id": task_id})).mappings().first()
            if before is None or before["status"] not in {"pending", "retry_wait", "blocked"}:
                raise ValueError("task cannot transition to ready")
            after = (await active.execute(text(
                "UPDATE tasks SET status='ready',next_run_at=now(),state_version=state_version+1,updated_at=now() "
                "WHERE id=:id RETURNING *"
            ), {"id": task_id})).mappings().one()
            await record_task_change(
                active,
                actor="task-service",
                action="task.ready",
                task_id=task_id,
                run_id=before["run_id"],
                before=before,
                after=after,
            )

    async def upsert_revision(self, *, repository_id: int, issue_number: int, task_type: str,
                              run_id: str, input_payload: dict, created_by: str,
                              priority: int = 100, session=None) -> RevisionView:
        if repository_id < 1 or issue_number < 1 or not task_type.strip() or not run_id.strip():
            raise ValueError("invalid stable task identity")
        input_hash = canonical_hash(input_payload)
        stable_key = f"{repository_id}:{issue_number}:{task_type}"
        dedupe_key = hashlib.sha256(f"{stable_key}:{input_hash}".encode()).hexdigest()
        async with _session(self.db, session) as active:
            await lock_audit_chain(active)
            async with active.begin_nested():
                await active.execute(text(
                    "INSERT INTO tasks(run_id,repository_id,issue_number,task_type,priority) "
                    "VALUES(:run_id,:repo,:issue,:kind,:priority) ON CONFLICT DO NOTHING"
                ), {"run_id": run_id, "repo": repository_id, "issue": issue_number, "kind": task_type, "priority": priority})
                task = (await active.execute(text(
                    "SELECT * FROM tasks WHERE repository_id=:repo AND issue_number=:issue AND task_type=:kind FOR UPDATE"
                ), {"repo": repository_id, "issue": issue_number, "kind": task_type})).mappings().one()
                existing = (await active.execute(text(
                    "SELECT * FROM task_revisions WHERE dedupe_key=:key"
                ), {"key": dedupe_key})).mappings().first()
                if existing:
                    return RevisionView(task["id"], existing["id"], existing["revision"], False)
                replaced_attempt = None
                if task["current_attempt_id"] is not None:
                    replaced_attempt = (await active.execute(text(
                        "SELECT a.id,a.revision_id,r.external_side_effect "
                        "FROM task_attempts a JOIN task_revisions r ON r.id=a.revision_id "
                        "WHERE a.id=:attempt AND a.task_id=:task "
                        "AND a.status IN ('leased','running') FOR UPDATE OF a"
                    ), {"attempt": task["current_attempt_id"], "task": task["id"]})).mappings().first()
                next_status = "pending"
                if replaced_attempt is not None:
                    next_status = "reconciling" if replaced_attempt["external_side_effect"] else "cancelled"
                    retired = await active.execute(text(
                        "UPDATE task_attempts SET status=:status,finished_at=now() "
                        "WHERE id=:attempt AND task_id=:task AND status IN ('leased','running')"
                    ), {"status": next_status, "attempt": replaced_attempt["id"], "task": task["id"]})
                    if retired.rowcount != 1:
                        raise RuntimeError("active attempt changed during revision replacement")
                    await QuotaService(self.db).release_attempt_in_session(
                        active, task["id"], replaced_attempt["id"],
                    )
                    if next_status == "cancelled":
                        next_status = "pending"
                latest = (await active.execute(text(
                    "SELECT * FROM task_revisions WHERE task_id=:id ORDER BY revision DESC LIMIT 1"
                ), {"id": task["id"]})).mappings().first()
                revision = 1 if latest is None else latest["revision"] + 1
                inserted = (await active.execute(text(
                    "INSERT INTO task_revisions(task_id,revision,dedupe_key,input_json,input_hash,created_reason,created_by,previous_revision_id) "
                    "VALUES(:task,:revision,:dedupe,CAST(:payload AS jsonb),:hash,'input_changed',:actor,:previous) RETURNING id"
                ), {"task": task["id"], "revision": revision, "dedupe": dedupe_key,
                    "payload": json.dumps(input_payload, sort_keys=True), "hash": input_hash,
                    "actor": created_by, "previous": None if latest is None else latest["id"]})).mappings().one()
                after = (await active.execute(text(
                    "UPDATE tasks SET current_revision_id=:revision,status=:status,current_attempt_id=NULL,"
                    "state_version=state_version+1,updated_at=now() WHERE id=:task RETURNING *"
                ), {"revision": inserted["id"], "status": next_status, "task": task["id"]})).mappings().one()
                payload = {
                    "revision": revision,
                    "revision_id": str(inserted["id"]),
                    "input_hash": input_hash,
                }
                if replaced_attempt is not None:
                    payload.update({
                        "replaced_attempt_id": str(replaced_attempt["id"]),
                        "replaced_revision_id": str(replaced_attempt["revision_id"]),
                        "replaced_attempt_status": (
                            "reconciling" if replaced_attempt["external_side_effect"] else "cancelled"
                        ),
                    })
                await record_task_change(
                    active,
                    actor=created_by,
                    action="task.revision_created",
                    task_id=task["id"],
                    run_id=task["run_id"],
                    before=task,
                    after=after,
                    payload=payload,
                )
                return RevisionView(task["id"], inserted["id"], revision, True)
