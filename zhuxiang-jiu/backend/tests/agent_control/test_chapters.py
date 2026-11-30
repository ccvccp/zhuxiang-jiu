import asyncio
import hashlib
import json
import secrets
import threading
from dataclasses import replace

import pytest
from sqlalchemy import text

from agent_control.chapters import ChapterEditConflict, ChapterService
from agent_control.rbac import AuthorizationDenied, Principal

pytestmark = pytest.mark.postgres

BEFORE_HASH = "a" * 64
AFTER_HASH = "b" * 64


async def _owner(db, user_id=1):
    token = secrets.token_urlsafe(32)
    async with db.session() as session:
        await session.execute(text("""
            INSERT INTO role_grants(subject_user_id,role,repository_id,granted_by,request_id)
            VALUES(:user,'system_owner',NULL,:user,:request)
            ON CONFLICT DO NOTHING
        """), {"user": user_id, "request": "chapter-fixture-owner"})
        await session.execute(text("""
            INSERT INTO reauth_tickets(user_id,token_hash,expires_at,mfa_verified)
            VALUES(:user,:hash,now()+interval '5 minutes',true)
        """), {"user": user_id, "hash": hashlib.sha256(token.encode()).hexdigest()})
    return Principal(user_id, "owner", "session-secret-never-log", reauth_token=token)


async def _prepare(db, run_id, tmp_path, revision=7):
    run_dir = tmp_path / run_id
    run_dir.mkdir(parents=True)
    async with db.session() as session:
        await session.execute(text(
            "UPDATE runs SET repository_id=1,document_revision=:revision,state_version=1 WHERE run_id=:run"
        ), {"revision": revision, "run": run_id})
    return run_dir


def _manifest(run_dir, revision=8, source_hash=AFTER_HASH, *, ready=True):
    return {
        "document": {
            "revision": revision,
            "source_hash": source_hash,
            "status": "delivered" if ready else "stale",
        },
        "review": {"word_ready": ready, "blockers": [] if ready else ["验收结论与真实证据不一致"]},
        "lifecycle": {"stage": "delivered" if ready else "acceptance"},
        "artifacts": {"docx": str(run_dir / "创新规划设计部署验收.docx") if ready else ""},
    }


def _updates(secret="chapter-body-must-not-be-audited"):
    return {"planning": {"content": {"scope": [secret], "password": "never-log-password"}}}


async def _events(db):
    async with db.session() as session:
        audits = (await session.execute(text("""
            SELECT action,result,request_id,run_id,before_hash,after_hash,
                   CAST(payload_json AS text) payload
            FROM audit_events WHERE action LIKE 'chapter.edit%' ORDER BY sequence
        """))).mappings().all()
        outbox = (await session.execute(text("""
            SELECT topic,aggregate_id,CAST(payload_json AS text) payload
            FROM notification_outbox WHERE topic LIKE 'chapter.edit%' ORDER BY created_at,event_id
        """))).mappings().all()
    return audits, outbox


async def test_edit_uses_rbac_mfa_two_phases_and_safe_audit(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    calls = []

    def updater(path, revision, source_hash, updates):
        calls.append((path, revision, source_hash, updates))
        return _manifest(run_dir)

    result = await ChapterService(db, tmp_path, updater=updater).edit(
        owner, run_id, 7, BEFORE_HASH, _updates(), "request-safe-1",
    )

    assert result.run_id == run_id
    assert result.request_id == "request-safe-1"
    assert result.before_source_hash == BEFORE_HASH
    assert result.after_source_hash == AFTER_HASH
    assert result.document_revision == 8
    assert result.word_ready is True
    assert result.result == "completed"
    assert result.run_relative_path == "创新规划设计部署验收.docx"
    assert calls[0][:3] == (run_dir, 7, BEFORE_HASH)
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version,lifecycle FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    assert dict(run) == {"document_revision": 8, "state_version": 2, "lifecycle": "delivered"}
    audits, outbox = await _events(db)
    assert [(row["action"], row["result"]) for row in audits] == [
        ("chapter.edit.requested", "allowed"),
        ("chapter.edit.completed", "succeeded"),
    ]
    assert [row["topic"] for row in outbox] == ["chapter.edit.requested", "chapter.edit.completed"]
    completed = audits[-1]
    payload = json.loads(completed["payload"])
    assert payload == {
        "run_id": run_id,
        "request_id": "request-safe-1",
        "before_source_hash": BEFORE_HASH,
        "before_document_revision": 7,
        "after_source_hash": AFTER_HASH,
        "document_revision": 8,
        "result": "completed",
        "file_result": "completed",
        "database_registered": True,
        "run_relative_path": "创新规划设计部署验收.docx",
    }
    from agent_control.audit import digest
    assert completed["before_hash"] == digest({
        "source_hash": BEFORE_HASH, "document_revision": 7,
    })
    assert completed["after_hash"] == digest({
        "source_hash": AFTER_HASH, "document_revision": 8,
    })
    assert json.loads(outbox[-1]["payload"]) == payload
    combined = json.dumps([dict(row) for row in [*audits, *outbox]], ensure_ascii=False)
    for secret in (
        "chapter-body-must-not-be-audited", "never-log-password", "password",
        owner.reauth_token, owner.session_token, str(tmp_path),
    ):
        assert secret not in combined
    for expected in (run_id, "request-safe-1", BEFORE_HASH, AFTER_HASH, "创新规划设计部署验收.docx"):
        assert expected in combined


async def test_file_update_does_not_hold_database_row_lock(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    entered = threading.Event()
    release = threading.Event()

    def updater(*args):
        entered.set()
        assert release.wait(10)
        return _manifest(run_dir)

    task = asyncio.create_task(ChapterService(db, tmp_path, updater=updater).edit(
        owner, run_id, 7, BEFORE_HASH, _updates(), "request-no-row-lock",
    ))
    assert await asyncio.to_thread(entered.wait, 10)
    async with db.session() as session:
        await session.execute(text("UPDATE runs SET topic='changed-without-blocking' WHERE run_id=:run"), {"run": run_id})
    release.set()
    result = await asyncio.wait_for(task, 10)
    assert result.document_revision == 8


async def test_rbac_denial_and_stale_database_revision_never_touch_files(db, run_id, tmp_path):
    await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    called = False

    def updater(*args):
        nonlocal called
        called = True
        raise AssertionError("file updater must not run")

    service = ChapterService(db, tmp_path, updater=updater)
    unprivileged = replace(owner, user_id=999)
    with pytest.raises(AuthorizationDenied):
        await service.edit(unprivileged, run_id, 7, BEFORE_HASH, _updates(), "request-denied")
    with pytest.raises(ValueError, match="revision"):
        await service.edit(owner, run_id, 6, BEFORE_HASH, _updates(), "request-stale-db")
    assert called is False
    audits, outbox = await _events(db)
    assert audits == [] and outbox == []


async def test_file_failure_is_recorded_as_failed_not_success(db, run_id, tmp_path):
    await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)

    def updater(*args):
        raise OSError("sensitive absolute path and token must not be logged")

    with pytest.raises(OSError, match="sensitive"):
        await ChapterService(db, tmp_path, updater=updater).edit(
            owner, run_id, 7, BEFORE_HASH, _updates(), "request-file-failure",
        )
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    assert dict(run) == {"document_revision": 7, "state_version": 1}
    audits, outbox = await _events(db)
    assert [(row["action"], row["result"]) for row in audits] == [
        ("chapter.edit.requested", "allowed"),
        ("chapter.edit.failed", "failed"),
    ]
    failed_payload = json.loads(audits[-1]["payload"])
    assert failed_payload["before_document_revision"] == 7
    assert failed_payload["before_source_hash"] == BEFORE_HASH
    assert failed_payload["after_source_hash"] == ""
    assert failed_payload["document_revision"] == 7
    assert failed_payload["file_result"] == "failed"
    assert failed_payload["database_registered"] is False
    assert "sensitive absolute path" not in audits[-1]["payload"]
    assert "OSError" in audits[-1]["payload"]
    assert [row["topic"] for row in outbox] == ["chapter.edit.requested", "chapter.edit.failed"]


@pytest.mark.parametrize("topic", ["chapter.edit.requested", "chapter.edit.completed"])
async def test_audit_or_outbox_failure_cannot_be_reported_as_success(db, run_id, tmp_path, monkeypatch, topic):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    calls = 0

    def updater(*args):
        nonlocal calls
        calls += 1
        return _manifest(run_dir)

    from agent_control.audit import AuditService
    original = AuditService.emit

    async def fail_emit(self, session, **kwargs):
        if kwargs["topic"] == topic:
            raise RuntimeError("outbox unavailable")
        return await original(self, session, **kwargs)

    monkeypatch.setattr(AuditService, "emit", fail_emit)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        await ChapterService(db, tmp_path, updater=updater).edit(
            owner, run_id, 7, BEFORE_HASH, _updates(), "request-audit-failure-" + topic,
        )
    assert calls == (0 if topic.endswith("requested") else 1)
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    assert dict(run) == {"document_revision": 7, "state_version": 1}
    audits, outbox = await _events(db)
    if topic.endswith("requested"):
        assert audits == []
    else:
        assert [row["action"] for row in audits] == ["chapter.edit.requested"]
    assert all(row["topic"] != topic for row in outbox)


async def test_result_registration_conflict_is_explicit_and_not_success(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    entered = threading.Event()
    release = threading.Event()

    def updater(*args):
        entered.set()
        assert release.wait(10)
        return _manifest(run_dir)

    task = asyncio.create_task(ChapterService(db, tmp_path, updater=updater).edit(
        owner, run_id, 7, BEFORE_HASH, _updates(), "request-registration-conflict",
    ))
    assert await asyncio.to_thread(entered.wait, 10)
    async with db.session() as session:
        await session.execute(text("UPDATE runs SET state_version=state_version+1 WHERE run_id=:run"), {"run": run_id})
    release.set()
    with pytest.raises(ChapterEditConflict, match="state_version|登记"):
        await asyncio.wait_for(task, 10)
    async with db.session() as session:
        run = (await session.execute(text(
            "SELECT document_revision,state_version FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    assert dict(run) == {"document_revision": 7, "state_version": 2}
    audits, outbox = await _events(db)
    assert [(row["action"], row["result"]) for row in audits] == [
        ("chapter.edit.requested", "allowed"),
        ("chapter.edit.conflict", "conflict"),
    ]
    assert all(row["result"] != "succeeded" for row in audits)
    assert [row["topic"] for row in outbox] == ["chapter.edit.requested", "chapter.edit.conflict"]
    conflict = audits[-1]
    payload = json.loads(conflict["payload"])
    assert payload == {
        "run_id": run_id,
        "request_id": "request-registration-conflict",
        "before_source_hash": BEFORE_HASH,
        "before_document_revision": 7,
        "after_source_hash": AFTER_HASH,
        "document_revision": 8,
        "result": "conflict",
        "file_result": "completed",
        "database_registered": False,
        "run_relative_path": "创新规划设计部署验收.docx",
    }
    assert json.loads(outbox[-1]["payload"]) == payload
    from agent_control.audit import digest
    assert conflict["before_hash"] == digest({
        "source_hash": BEFORE_HASH, "document_revision": 7,
    })
    assert conflict["after_hash"] == digest({
        "source_hash": AFTER_HASH, "document_revision": 8,
    })
    combined = json.dumps([dict(row) for row in [*audits, *outbox]], ensure_ascii=False)
    assert str(tmp_path) not in combined
    assert "chapter-body-must-not-be-audited" not in combined
    assert "never-log-password" not in combined


async def test_stale_file_failure_does_not_fence_successful_file_result(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner_a, owner_b = await asyncio.gather(_owner(db), _owner(db))
    file_updated = threading.Event()
    allow_a_return = threading.Event()
    old_chapters = {"planning": {"content": {"scope": ["before"]}}}
    (run_dir / "chapters.json").write_text(json.dumps(old_chapters), encoding="utf-8")
    (run_dir / "manifest.json").write_text(
        json.dumps(_manifest(run_dir, revision=7, source_hash=BEFORE_HASH)), encoding="utf-8",
    )

    def file_hash(chapters):
        canonical = json.dumps(chapters, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def updater(path, revision, source_hash, updates):
        current = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        current_chapters = json.loads((run_dir / "chapters.json").read_text(encoding="utf-8"))
        if revision != current["document"]["revision"] or source_hash != file_hash(current_chapters):
            raise ValueError("document revision or source hash 已变化")
        new_chapters = {"planning": {"content": {"scope": ["A-file-result"]}}}
        after_hash = file_hash(new_chapters)
        new_manifest = _manifest(run_dir, revision=8, source_hash=after_hash)
        (run_dir / "chapters.json").write_text(json.dumps(new_chapters), encoding="utf-8")
        (run_dir / "manifest.json").write_text(json.dumps(new_manifest), encoding="utf-8")
        (run_dir / "创新规划设计部署验收.docx").write_bytes(b"A actual file result")
        file_updated.set()
        assert allow_a_return.wait(10)
        return new_manifest

    service = ChapterService(db, tmp_path, updater=updater)
    task_a = asyncio.create_task(service.edit(
        owner_a, run_id, 7, file_hash(old_chapters), _updates("chapter-A-secret-body"),
        "request-interleave-A",
    ))
    assert await asyncio.to_thread(file_updated.wait, 10)
    task_b = asyncio.create_task(service.edit(
        owner_b, run_id, 7, file_hash(old_chapters), _updates("chapter-B-secret-body"),
        "request-interleave-B",
    ))
    with pytest.raises(ValueError, match="revision|source hash"):
        await asyncio.wait_for(task_b, 10)

    # B 的 failed 已先登记，但不能推进 run version 或改写文档状态。
    async with db.session() as session:
        run_after_b = (await session.execute(text(
            "SELECT document_revision,state_version,lifecycle FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    allow_a_return.set()
    outcome_a = (await asyncio.gather(task_a, return_exceptions=True))[0]

    assert dict(run_after_b) == {
        "document_revision": 7, "state_version": 1, "lifecycle": "intake",
    }
    assert not isinstance(outcome_a, Exception)
    assert outcome_a.result == "completed"
    disk_chapters = json.loads((run_dir / "chapters.json").read_text(encoding="utf-8"))
    disk_manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    actual_after_hash = file_hash(disk_chapters)
    assert outcome_a.after_source_hash == actual_after_hash
    assert disk_manifest["document"]["source_hash"] == actual_after_hash
    assert disk_manifest["document"]["revision"] == 8
    async with db.session() as session:
        final_run = (await session.execute(text(
            "SELECT document_revision,state_version,lifecycle FROM runs WHERE run_id=:run"
        ), {"run": run_id})).mappings().one()
    assert dict(final_run) == {
        "document_revision": 8, "state_version": 2, "lifecycle": "delivered",
    }

    audits, outbox = await _events(db)
    assert [(row["request_id"], row["action"]) for row in audits] == [
        ("request-interleave-A", "chapter.edit.requested"),
        ("request-interleave-B", "chapter.edit.requested"),
        ("request-interleave-B", "chapter.edit.failed"),
        ("request-interleave-A", "chapter.edit.completed"),
    ]
    completed = [row for row in audits if row["action"] == "chapter.edit.completed"]
    assert len(completed) == 1
    payload = json.loads(completed[0]["payload"])
    assert payload["before_document_revision"] == 7
    assert payload["before_source_hash"] == file_hash(old_chapters)
    assert payload["document_revision"] == 8
    assert payload["after_source_hash"] == actual_after_hash
    assert payload["database_registered"] is True
    assert payload["run_relative_path"] == "创新规划设计部署验收.docx"
    assert len([row for row in outbox if row["topic"] == "chapter.edit.completed"]) == 1
    combined = json.dumps([dict(row) for row in [*audits, *outbox]], ensure_ascii=False)
    for forbidden in (
        "chapter-A-secret-body", "chapter-B-secret-body", "never-log-password", str(tmp_path),
    ):
        assert forbidden not in combined


async def test_concurrent_edits_have_one_completed_result(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    first_owner, second_owner = await asyncio.gather(_owner(db), _owner(db))
    state = {"revision": 7, "hash": BEFORE_HASH}
    lock = threading.Lock()

    def updater(path, revision, source_hash, updates):
        with lock:
            if revision != state["revision"] or source_hash != state["hash"]:
                raise ValueError("document revision or source hash 已变化")
            state["revision"] += 1
            state["hash"] = AFTER_HASH if state["revision"] == 8 else "c" * 64
            return _manifest(run_dir, state["revision"], state["hash"])

    service = ChapterService(db, tmp_path, updater=updater)
    outcomes = await asyncio.gather(
        service.edit(first_owner, run_id, 7, BEFORE_HASH, _updates("first-body"), "request-concurrent-1"),
        service.edit(second_owner, run_id, 7, BEFORE_HASH, _updates("second-body"), "request-concurrent-2"),
        return_exceptions=True,
    )
    successes = [item for item in outcomes if not isinstance(item, Exception)]
    assert len(successes) == 1
    assert len([item for item in outcomes if isinstance(item, Exception)]) == 1
    audits, _ = await _events(db)
    assert len([row for row in audits if row["result"] == "succeeded"]) == 1


async def test_blocked_rereview_is_not_special_cased_to_word_success(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)

    def updater(*args):
        return _manifest(run_dir, revision=7, ready=False)

    result = await ChapterService(db, tmp_path, updater=updater).edit(
        owner, run_id, 7, BEFORE_HASH, _updates(), "request-blocked-rereview",
    )
    assert result.result == "blocked"
    assert result.word_ready is False
    assert result.run_relative_path == ""
    assert result.document_revision == 7
    audits, outbox = await _events(db)
    assert audits[-1]["action"] == "chapter.edit.blocked"
    assert audits[-1]["result"] == "blocked"
    assert outbox[-1]["topic"] == "chapter.edit.blocked"
    payload = json.loads(audits[-1]["payload"])
    assert payload["before_document_revision"] == 7
    assert payload["before_source_hash"] == BEFORE_HASH
    assert payload["document_revision"] == 7
    assert payload["after_source_hash"] == AFTER_HASH
    assert payload["file_result"] == "blocked"
    assert payload["database_registered"] is True
    assert payload["run_relative_path"] == ""
    assert json.loads(outbox[-1]["payload"]) == payload
    from agent_control.audit import digest
    assert audits[-1]["before_hash"] == digest({
        "source_hash": BEFORE_HASH, "document_revision": 7,
    })
    assert audits[-1]["after_hash"] == digest({
        "source_hash": AFTER_HASH, "document_revision": 7,
    })


async def test_run_id_and_result_path_cannot_escape_run_root(db, run_id, tmp_path):
    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    service = ChapterService(db, tmp_path, updater=lambda *args: _manifest(run_dir))
    with pytest.raises(ValueError, match="run_id"):
        await service.edit(owner, "../escape", 7, BEFORE_HASH, _updates(), "request-path-escape")

    def unsafe(*args):
        manifest = _manifest(run_dir)
        manifest["artifacts"]["docx"] = str(tmp_path / "outside.docx")
        return manifest

    fresh_owner = await _owner(db)
    with pytest.raises(ValueError, match="路径|path"):
        await ChapterService(db, tmp_path, updater=unsafe).edit(
            fresh_owner, run_id, 7, BEFORE_HASH, _updates(), "request-unsafe-result-path",
        )
    audits, _ = await _events(db)
    assert all(row["result"] != "succeeded" for row in audits)


async def test_audit_chain_lock_precedes_run_row_lock_in_every_phase(db, run_id, tmp_path):
    from sqlalchemy import event

    run_dir = await _prepare(db, run_id, tmp_path)
    owner = await _owner(db)
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(db._engine.sync_engine, "before_cursor_execute", capture)
    try:
        await ChapterService(
            db, tmp_path, updater=lambda *args: _manifest(run_dir),
        ).edit(owner, run_id, 7, BEFORE_HASH, _updates(), "request-lock-order")
    finally:
        event.remove(db._engine.sync_engine, "before_cursor_execute", capture)

    request_lock = next(
        index for index, statement in enumerate(statements)
        if "FROM runs" in statement and statement.endswith("FOR UPDATE")
    )
    result_lock = next(
        index for index, statement in enumerate(statements)
        if statement.startswith("UPDATE runs SET document_revision")
    )
    assert request_lock > 0 and "pg_advisory_xact_lock" in statements[request_lock - 1]
    assert result_lock > 0 and "pg_advisory_xact_lock" in statements[result_lock - 1]
