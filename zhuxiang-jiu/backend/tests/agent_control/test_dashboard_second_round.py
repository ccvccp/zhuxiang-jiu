import hashlib
import json
import secrets

import pytest
from sqlalchemy import event, text

from agent_control.audit import AuditService, lock_audit_chain
from agent_control.chapters import ChapterService
from agent_control.operations import ControlOperations
from agent_control.rbac import AuthorizationDenied, Principal
from agent_control.tasks import TaskService

pytestmark = pytest.mark.postgres

OWNER = Principal(1, "owner", "review-owner-session")
VIEWER = Principal(2, "repo-viewer", "review-repository-viewer")


@pytest.fixture(autouse=True)
async def second_round_grants(db):
    async with db.session() as session:
        await session.execute(text("""
            TRUNCATE role_grants,reauth_tickets,quota_reservations,quota_accounts,
                     control_requests
        """))
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,run_id,granted_by,request_id)
            VALUES
              (1,'system_owner',NULL,'',1,'second-round-owner'),
              (2,'viewer',1,'',1,'second-round-viewer')
        """))


def _source_hash(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _ticket(db, token, *, expires="now()+interval '5 minutes'"):
    async with db.session() as session:
        await session.execute(text(f"""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(1,:hash,{expires},true)
        """), {"hash": hashlib.sha256(token.encode()).hexdigest()})


async def _task(db, run_id, issue):
    service = TaskService(db)
    view = await service.upsert_revision(
        repository_id=1, issue_number=issue, task_type="develop", run_id=run_id,
        input_payload={"body": "second round"}, created_by="second-round-test",
    )
    await service.mark_ready(view.task_id)
    return view


async def _crash_after_file_before_terminal_registration(db, run_id, tmp_path, monkeypatch):
    """Leave a verified file, one requested audit, and an incomplete control request."""
    run_dir = tmp_path / run_id
    run_dir.mkdir()
    updates = {"planning": {"content": {"scope": ["verified second-round recovery"]}}}
    calls = []

    def updater(path, revision, source_hash, requested_updates):
        calls.append((revision, source_hash))
        assert updates == requested_updates
        (run_dir / "chapters.json").write_text(json.dumps(updates), encoding="utf-8")
        manifest = {
            "document": {
                "revision": 3, "source_hash": _source_hash(updates), "status": "delivered",
            },
            "review": {"word_ready": True, "blockers": []},
            "lifecycle": {"stage": "delivered"},
            "artifacts": {"docx": str(run_dir / "result.docx")},
        }
        (run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET document_revision=2,state_version=1 WHERE run_id=:run"
        ), {"run": run_id})
    original_token = secrets.token_urlsafe(32)
    await _ticket(db, original_token)
    terminal_injected = False
    original_record = ChapterService._record

    async def inject_terminal_crash(service, session, **kwargs):
        nonlocal terminal_injected
        if (kwargs["action"] in {"chapter.edit.completed", "chapter.edit.blocked"}
                and not terminal_injected):
            terminal_injected = True
            raise RuntimeError("injected post-file pre-terminal crash")
        return await original_record(service, session, **kwargs)

    monkeypatch.setattr(ChapterService, "_record", inject_terminal_crash)
    operations = ControlOperations(db, runs_root=str(tmp_path), chapter_updater=updater)
    original_complete = operations._complete_request

    async def crash_before_failure_registration(session, request_id, response):
        if response.get("state") == "failed" and terminal_injected:
            raise RuntimeError("injected process exit before failure registration")
        await original_complete(session, request_id, response)

    operations._complete_request = crash_before_failure_registration
    with pytest.raises(RuntimeError, match="injected"):
        await operations.edit_chapters(
            OWNER, run_id, 2, "b" * 64, updates, "second-round-recovery", original_token,
        )
    assert len(calls) == 1
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
        assert dict(run) == {"document_revision": 2, "state_version": 1}
        assert (await session.execute(text(
            "SELECT action,result FROM audit_events ORDER BY sequence"
        ))).mappings().all() == [{"action": "chapter.edit.requested", "result": "allowed"}]
        assert (await session.execute(text(
            "SELECT topic FROM notification_outbox"
        ))).scalars().all() == ["chapter.edit.requested"]
        assert (await session.execute(text(
            "SELECT response_json FROM control_requests WHERE request_id='second-round-recovery'"
        ))).scalar_one() is None
    return operations, updates, calls


async def _assert_recovery_denial_has_no_writes(db, run_id):
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version,lifecycle FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
        assert run["document_revision"] == 2 and run["state_version"] == 1
        events = (await session.execute(text(
            "SELECT action,result FROM audit_events ORDER BY sequence"
        ))).mappings().all()
        assert [dict(row) for row in events] == [{
            "action": "chapter.edit.requested", "result": "allowed",
        }]
        assert (await session.execute(text(
            "SELECT topic FROM notification_outbox"
        ))).scalars().all() == ["chapter.edit.requested"]
        assert (await session.execute(text(
            "SELECT response_json FROM control_requests WHERE request_id='second-round-recovery'"
        ))).scalar_one() is None


@pytest.mark.parametrize("mode", ["revoked", "narrowed", "invalid_mfa", "expired_mfa"])
async def test_chapter_recovery_rechecks_current_rbac_and_mfa_without_side_effects(
    db, run_id, tmp_path, monkeypatch, mode,
):
    operations, updates, calls = await _crash_after_file_before_terminal_registration(
        db, run_id, tmp_path, monkeypatch,
    )
    token = secrets.token_urlsafe(32)
    if mode in {"revoked", "narrowed"}:
        await _ticket(db, token)
        async with db.session() as session:
            await session.execute(text(
                "UPDATE role_grants SET revoked_at=now() WHERE subject_user_id=1"
            ))
            if mode == "narrowed":
                await session.execute(text("""
                    INSERT INTO role_grants(
                      subject_user_id,role,repository_id,run_id,granted_by,request_id
                    ) VALUES(1,'maintainer',1,'another-run',1,'second-round-narrowed')
                """))
    elif mode == "invalid_mfa":
        token = "definitely-not-a-valid-reauth-ticket"
    else:
        await _ticket(db, token, expires="now()-interval '1 second'")

    with pytest.raises(AuthorizationDenied):
        await operations.edit_chapters(
            OWNER, run_id, 2, "b" * 64, updates, "second-round-recovery", token,
        )
    await _assert_recovery_denial_has_no_writes(db, run_id)
    assert len(calls) == 1


async def test_chapter_recovery_with_exact_scope_and_fresh_mfa_only_registers_result(
    db, run_id, tmp_path, monkeypatch,
):
    operations, updates, calls = await _crash_after_file_before_terminal_registration(
        db, run_id, tmp_path, monkeypatch,
    )
    token = secrets.token_urlsafe(32)
    await _ticket(db, token)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE role_grants SET revoked_at=now() WHERE subject_user_id=1"
        ))
        await session.execute(text("""
            INSERT INTO role_grants(
              subject_user_id,role,repository_id,run_id,granted_by,request_id
            ) VALUES(1,'maintainer',1,:run,1,'second-round-exact-scope')
        """), {"run": run_id})

    recovered = await operations.edit_chapters(
        OWNER, run_id, 2, "b" * 64, updates, "second-round-recovery", token,
    )
    assert recovered["result"] == "completed"
    assert recovered["afterSourceHash"] == _source_hash(updates)
    assert len(calls) == 1, "recovery must not invoke the updater again"
    async with db.session() as session:
        assert (await session.execute(text(
            "SELECT document_revision FROM runs WHERE run_id=:run"
        ), {"run": run_id})).scalar_one() == 3
        assert (await session.execute(text(
            "SELECT count(*) FROM audit_events WHERE action='chapter.edit.completed'"
        ))).scalar_one() == 1
        assert (await session.execute(text(
            "SELECT count(*) FROM reauth_tickets WHERE consumed_at IS NOT NULL"
        ))).scalar_one() == 2


async def test_audit_export_follows_every_stable_cursor_page_with_order_and_scope(db, run_id):
    other_run = "second-round-other-run"
    async with db.session() as session:
        await session.execute(text(
            "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,2,'other')"
        ), {"run": other_run})
    audit = AuditService()
    async with db.session() as session:
        await lock_audit_chain(session)
        for index in range(10):
            target_run = run_id if index < 7 else other_run
            await audit.append(
                session, actor="external-reviewer", action="task.pause",
                resource_type="run", resource_id=target_run, run_id=target_run,
                request_id=f"second-round-export-{index}", result="allowed",
                payload={"secret": "never-export-payload"},
            )
    operations = ControlOperations(db)
    original_query = operations._audit_query
    calls = []

    async def two_row_pages(principal, limit, **filters):
        calls.append(filters.get("cursor"))
        return await original_query(principal, min(limit, 2), **filters)

    operations._audit_query = two_row_pages
    owner_export = await operations.export_audit(OWNER, action="task.pause", result="allowed")
    assert len(calls) == 5 and calls[0] is None
    assert len(owner_export["data"]) == 10
    assert owner_export["meta"] == {
        "readOnly": True, "truncated": False, "complete": True, "count": 10,
    }
    sequences = [row["sequence"] for row in owner_export["data"]]
    assert sequences == sorted(sequences, reverse=True) and len(set(sequences)) == 10
    assert {row["requestId"] for row in owner_export["data"]} == {
        f"second-round-export-{index}" for index in range(10)
    }
    assert all("payload" not in row for row in owner_export["data"])

    calls.clear()
    viewer_export = await operations.export_audit(VIEWER, action="task.pause", result="allowed")
    assert len(calls) == 4
    assert len(viewer_export["data"]) == 7
    assert {row["runId"] for row in viewer_export["data"]} == {run_id}
    viewer_sequences = [row["sequence"] for row in viewer_export["data"]]
    assert viewer_sequences == sorted(viewer_sequences, reverse=True)


async def test_task_without_current_revision_returns_null(db, run_id):
    task = await _task(db, run_id, 901)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE tasks SET current_revision_id=NULL WHERE id=:id"
        ), {"id": task.task_id})
    rows = await ControlOperations(db).list_tasks(OWNER)
    view = next(row for row in rows if row["id"] == str(task.task_id))
    assert view["currentRevision"] is None


def _capture_sql(db):
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.lower().split()))

    event.listen(db._engine.sync_engine, "before_cursor_execute", capture)
    return statements, capture


def _stop_capture(db, capture):
    event.remove(db._engine.sync_engine, "before_cursor_execute", capture)


async def test_task_read_model_batches_dependency_and_artifact_queries(db, run_id):
    for issue in range(910, 913):
        await _task(db, run_id, issue)
    statements, capture = _capture_sql(db)
    try:
        rows = await ControlOperations(db).list_tasks(OWNER)
    finally:
        _stop_capture(db, capture)
    assert len(rows) == 3
    assert sum("from task_dependencies d join tasks p" in sql for sql in statements) == 1
    assert sum("from artifacts ar join task_attempts a" in sql for sql in statements) == 1


async def test_run_read_model_batches_task_and_artifact_queries(db, run_id):
    async with db.session() as session:
        for suffix in ("b", "c"):
            await session.execute(text(
                "INSERT INTO runs(run_id,repository_id,topic) VALUES(:run,1,'batch')"
            ), {"run": f"{run_id}-{suffix}"})
    statements, capture = _capture_sql(db)
    try:
        rows = await ControlOperations(db).list_runs(OWNER)
    finally:
        _stop_capture(db, capture)
    assert len(rows) == 3
    assert sum("from tasks t left join task_revisions rev" in sql for sql in statements) == 1
    assert sum("from artifacts where run_id=" in sql for sql in statements) == 1


async def test_attempt_read_model_batches_artifact_queries(db, run_id):
    task = await _task(db, run_id, 920)
    async with db.session() as session:
        attempt_ids = (await session.execute(text("""
            INSERT INTO task_attempts(
              task_id,revision_id,attempt_number,worker_id,lease_token_hash,status,
              leased_at,lease_expires_at,heartbeat_at,finished_at
            )
            SELECT t.id,t.current_revision_id,n,'worker-batch','hash','failed',
                   now(),now(),now(),now()
            FROM tasks t CROSS JOIN (VALUES(1),(2)) AS numbers(n)
            WHERE t.id=:task RETURNING id
        """), {"task": task.task_id})).scalars().all()
        for index, attempt_id in enumerate(attempt_ids):
            await session.execute(text("""
                INSERT INTO artifacts(run_id,attempt_id,artifact_type,path,sha256,source)
                VALUES(:run,:attempt,'patch',:path,:sha,'second-round-test')
            """), {
                "run": run_id, "attempt": attempt_id, "path": f"evidence-{index}.patch",
                "sha": str(index) * 64,
            })
    statements, capture = _capture_sql(db)
    try:
        rows = await ControlOperations(db).list_attempts(OWNER, task.task_id)
    finally:
        _stop_capture(db, capture)
    assert len(rows) == 2 and all(len(row["artifacts"]) == 1 for row in rows)
    assert sum("from artifacts where attempt_id=" in sql for sql in statements) == 1
